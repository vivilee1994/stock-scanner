"""yfinance 批量資料拉取與本機快取模組。

設計重點：
- 只用 yfinance（規則硬約束），不引入任何需要 API Key 的數據源。
- 批次呼叫 ``yf.download``（每批 BATCH_SIZE 檔）降低被 Yahoo 限流的機率。
- 每檔股票各自快取為 pickle，TTL 內不重複打 API，適合 Streamlit 反覆操作。
- 單檔股票解析失敗不影響其他股票（全部以 try/except 包裹）。

快取目錄可透過環境變數 ``STOCK_SCANNER_CACHE_DIR`` 指定，預設為專案下的 ``.cache``。
"""

from __future__ import annotations

import json
import logging
import os
import pickle
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Iterable, Sequence

import pandas as pd
import yfinance as yf

logger = logging.getLogger(__name__)

#: 快取根目錄
CACHE_DIR: Path = Path(os.environ.get("STOCK_SCANNER_CACHE_DIR", ".cache"))
#: OHLCV 快取目錄
OHLCV_DIR: Path = CACHE_DIR / "ohlcv"
#: 股票名稱快取檔案
NAMES_FILE: Path = CACHE_DIR / "names.json"
#: OHLCV 快取有效時數（盤中重複查詢不再打 API；收盤後新資料最多延遲 6 小時）
CACHE_TTL_HOURS: float = 6.0
#: 名稱快取有效天數
NAME_CACHE_TTL_DAYS: float = 30.0
#: 每批向 yfinance 請求的股票數量
BATCH_SIZE: int = 40
#: 標準化後的欄位順序
COLUMNS: tuple[str, ...] = ("open", "high", "low", "close", "volume")
#: 是否使用除權息還原價格（預設否：推播收盤價與看盤軟體一致）
AUTO_ADJUST: bool = os.environ.get("STOCK_SCANNER_AUTO_ADJUST", "0").strip() == "1"


# ---------------------------------------------------------------------------
# 資料正規化
# ---------------------------------------------------------------------------


def normalize_ohlcv(raw: pd.DataFrame | None) -> pd.DataFrame:
    """把 yfinance 回傳的 DataFrame 正規化為統一格式。

    轉換內容：欄位轉小寫、只保留 OHLCV、數值轉 float、索引轉為 tz-naive 的
    DatetimeIndex、排序並去除重複日期、移除收盤價為 NaN 的列。

    Args:
        raw: ``yf.download`` 回傳的單一股票 DataFrame，或 None。

    Returns:
        欄位為 open/high/low/close/volume 的 DataFrame；無法使用時回傳空 DataFrame。
    """
    if raw is None or len(raw) == 0:
        return pd.DataFrame(columns=list(COLUMNS))

    df = raw.copy()
    df.columns = [str(col).strip().lower().replace(" ", "_") for col in df.columns]

    if not all(col in df.columns for col in COLUMNS):
        return pd.DataFrame(columns=list(COLUMNS))

    df = df[list(COLUMNS)].apply(pd.to_numeric, errors="coerce")
    df = df.dropna(subset=["close"])
    df["volume"] = df["volume"].fillna(0.0)

    index = pd.to_datetime(df.index, errors="coerce")
    if isinstance(index, pd.DatetimeIndex) and index.tz is not None:
        index = index.tz_localize(None)
    df.index = index
    df = df.loc[~df.index.isna()]
    df = df.sort_index()
    df = df.loc[~df.index.duplicated(keep="last")]
    df.index.name = "date"
    return df.astype(float)


# ---------------------------------------------------------------------------
# 快取工具
# ---------------------------------------------------------------------------


def _cache_path(symbol: str) -> Path:
    """取得單一股票 OHLCV 快取檔路徑。

    Args:
        symbol: 股票代碼（例如 ``2330.TW``、``AAPL``）。

    Returns:
        快取檔案的完整路徑。
    """
    safe = symbol.replace("/", "_").replace("\\", "_").replace("..", "_")
    return OHLCV_DIR / f"{safe}.pkl"


def _is_fresh(path: Path, ttl_hours: float) -> bool:
    """判斷快取檔是否仍在有效期內。

    Args:
        path: 快取檔路徑。
        ttl_hours: 有效時數。

    Returns:
        檔案存在且未超過 TTL 時為 True。
    """
    try:
        if not path.exists():
            return False
        age_hours = (time.time() - path.stat().st_mtime) / 3600.0
        return age_hours <= ttl_hours
    except OSError:
        return False


def load_cache(symbol: str) -> pd.DataFrame | None:
    """讀取單一股票的 OHLCV 快取。

    Args:
        symbol: 股票代碼。

    Returns:
        快取 DataFrame；不存在或讀取失敗時回傳 None。
    """
    path = _cache_path(symbol)
    if not path.exists():
        return None
    try:
        with path.open("rb") as handle:
            obj = pickle.load(handle)
        if isinstance(obj, pd.DataFrame) and len(obj) > 0:
            return normalize_ohlcv(obj)
    except Exception as exc:  # 快取壞掉不應影響主流程
        logger.warning("讀取快取失敗（%s）：%s", symbol, exc)
    return None


def save_cache(symbol: str, df: pd.DataFrame) -> None:
    """寫入單一股票的 OHLCV 快取（失敗僅記 log）。

    Args:
        symbol: 股票代碼。
        df: 正規化後的 OHLCV DataFrame。
    """
    try:
        OHLCV_DIR.mkdir(parents=True, exist_ok=True)
        with _cache_path(symbol).open("wb") as handle:
            pickle.dump(df, handle)
    except Exception as exc:
        logger.warning("寫入快取失敗（%s）：%s", symbol, exc)


# ---------------------------------------------------------------------------
# yfinance 批量拉取
# ---------------------------------------------------------------------------


def _extract_symbol_frame(raw: pd.DataFrame | None, symbol: str) -> pd.DataFrame | None:
    """從 ``yf.download`` 的結果中取出單一股票的 DataFrame。

    yfinance 在多檔查詢時會回傳 MultiIndex 欄位（外層為代碼），
    但不同版本／單檔查詢時可能只回傳單層欄位，這裡兩種都處理。

    Args:
        raw: ``yf.download`` 的回傳值。
        symbol: 要取出的股票代碼。

    Returns:
        該股票的 DataFrame；找不到時回傳 None。
    """
    if raw is None or len(raw) == 0:
        return None
    if isinstance(raw.columns, pd.MultiIndex):
        if symbol in raw.columns.get_level_values(0):
            return raw[symbol]
        if symbol in raw.columns.get_level_values(1):
            return raw.xs(symbol, axis=1, level=1)
        return None
    return raw


def _download_batch(batch: Sequence[str], period: str, interval: str) -> pd.DataFrame | None:
    """呼叫 ``yf.download`` 拉取一批股票，相容不同版本的參數差異。

    Args:
        batch: 股票代碼清單。
        period: 拉取期間（例如 ``1y``）。
        interval: K 線週期（選股固定用日線 ``1d``）。

    Returns:
        ``yf.download`` 的原始結果；失敗時回傳 None。
    """
    kwargs: dict[str, object] = {
        "tickers": list(batch),
        "period": period,
        "interval": interval,
        "group_by": "ticker",
        "auto_adjust": AUTO_ADJUST,
        "progress": False,
        "threads": True,
    }
    try:
        return yf.download(**kwargs, timeout=30)
    except TypeError:
        # 少數舊版 yfinance 沒有 timeout 參數
        try:
            return yf.download(**kwargs)
        except Exception as exc:
            logger.warning("yfinance 拉取失敗（%s）：%s", ", ".join(batch[:5]), exc)
            return None
    except Exception as exc:
        logger.warning("yfinance 拉取失敗（%s）：%s", ", ".join(batch[:5]), exc)
        return None


def fetch_ohlcv(
    tickers: Iterable[str],
    period: str = "1y",
    interval: str = "1d",
    use_cache: bool = True,
    ttl_hours: float = CACHE_TTL_HOURS,
    batch_size: int = BATCH_SIZE,
) -> dict[str, pd.DataFrame]:
    """批量拉取多檔股票的日線 OHLCV，並使用本機快取。

    Args:
        tickers: 股票代碼清單（台股需含 ``.TW``／``.TWO`` 後綴）。
        period: 拉取期間，預設一年（美股計算 MA200 至少需要 200 根 K 棒）。
        interval: K 線週期，預設日線。
        use_cache: 是否使用快取。
        ttl_hours: 快取有效時數。
        batch_size: 每批向 yfinance 請求的檔數。

    Returns:
        ``{代碼: 正規化 OHLCV DataFrame}``；抓不到資料的代碼不會出現在字典中。
    """
    symbols: list[str] = [
        str(ticker).strip().upper() for ticker in dict.fromkeys(tickers) if str(ticker).strip()
    ]
    result: dict[str, pd.DataFrame] = {}
    pending: list[str] = []

    for symbol in symbols:
        cached = load_cache(symbol) if use_cache and _is_fresh(_cache_path(symbol), ttl_hours) else None
        if cached is not None and len(cached) > 0:
            result[symbol] = cached
        else:
            pending.append(symbol)

    for start in range(0, len(pending), max(1, batch_size)):
        batch = pending[start : start + batch_size]
        logger.info("向 yfinance 拉取 %d 檔（前幾檔：%s）", len(batch), ", ".join(batch[:5]))
        raw = _download_batch(batch, period, interval)
        if raw is None:
            continue
        for symbol in batch:
            try:
                frame = _extract_symbol_frame(raw, symbol)
                normalized = normalize_ohlcv(frame)
                if normalized.empty:
                    logger.warning("yfinance 無有效資料：%s", symbol)
                    continue
                result[symbol] = normalized
                save_cache(symbol, normalized)
            except Exception as exc:  # 單檔失敗不影響其他股票
                logger.warning("解析 %s 失敗：%s", symbol, exc)

    # 網路失敗時，退回使用過期快取，至少讓頁面有資料可看
    missing = [symbol for symbol in symbols if symbol not in result]
    if missing and use_cache:
        for symbol in missing:
            stale = load_cache(symbol)
            if stale is not None and len(stale) > 0:
                logger.info("%s 無新資料，改用過期快取", symbol)
                result[symbol] = stale

    return result


# ---------------------------------------------------------------------------
# 股票名稱查詢（僅用於顯示，失敗不影響選股）
# ---------------------------------------------------------------------------


def _load_name_cache() -> dict[str, dict[str, object]]:
    """讀取名稱快取檔。

    Returns:
        ``{代碼: {"name": 名稱, "ts": 更新時間 epoch 秒}}``。
    """
    try:
        if NAMES_FILE.exists():
            with NAMES_FILE.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict):
                return data
    except Exception as exc:
        logger.warning("讀取名稱快取失敗：%s", exc)
    return {}


def _save_name_cache(cache: dict[str, dict[str, object]]) -> None:
    """寫入名稱快取檔（失敗僅記 log）。

    Args:
        cache: 名稱快取字典。
    """
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with NAMES_FILE.open("w", encoding="utf-8") as handle:
            json.dump(cache, handle, ensure_ascii=False, indent=2)
    except Exception as exc:
        logger.warning("寫入名稱快取失敗：%s", exc)


def _lookup_name(symbol: str) -> str | None:
    """向 yfinance 查詢單一股票的中文／英文名稱。

    Args:
        symbol: 股票代碼。

    Returns:
        名稱字串；查不到時回傳 None。
    """
    try:
        info = yf.Ticker(symbol).info or {}
        for key in ("shortName", "longName", "displayName", "symbol"):
            value = info.get(key)
            if value:
                return str(value).strip()
    except Exception as exc:
        logger.warning("取得名稱失敗（%s）：%s", symbol, exc)
    return None


def fetch_names(
    tickers: Iterable[str],
    use_cache: bool = True,
    ttl_days: float = NAME_CACHE_TTL_DAYS,
    max_workers: int = 4,
) -> dict[str, str]:
    """批量取得股票顯示名稱（有 30 天快取，查不到就不回傳該代碼）。

    Args:
        tickers: 股票代碼清單。
        use_cache: 是否使用名稱快取。
        ttl_days: 名稱快取有效天數。
        max_workers: 同時查詢的執行緒數（避免觸發 Yahoo 限流）。

    Returns:
        ``{代碼: 名稱}``，查不到名稱的代碼不會出現在字典中。
    """
    symbols: list[str] = [
        str(ticker).strip().upper() for ticker in dict.fromkeys(tickers) if str(ticker).strip()
    ]
    if not symbols:
        return {}

    cache = _load_name_cache() if use_cache else {}
    now = time.time()
    names: dict[str, str] = {}
    pending: list[str] = []

    for symbol in symbols:
        entry = cache.get(symbol)
        if isinstance(entry, dict) and entry.get("name"):
            age_days = (now - float(entry.get("ts", 0))) / 86400.0
            if age_days <= ttl_days:
                names[symbol] = str(entry["name"])
                continue
        pending.append(symbol)

    if pending:
        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
            for symbol, name in zip(pending, pool.map(_lookup_name, pending)):
                if name:
                    names[symbol] = name
                    cache[symbol] = {"name": name, "ts": now}
        if use_cache:
            _save_name_cache(cache)

    return names
