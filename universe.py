"""掃描候選池（universe）：自動擴充每日掃描範圍。

兩種來源，**價格資料一律仍由** :mod:`fetcher` **（yfinance）取得**：

- **美股**：``yfinance`` 內建 screener（``yf.screen``）抓當日熱門／強勢股清單，
  100% 使用 yfinance，不需要任何 API Key。
- **台股**：TWSE／TPEx 公開 OpenAPI 的「上市公司基本資料」與「上櫃公司基本資料」，
  **只取公司代號與簡稱（完全不含價格資料）**，再組出 ``.TW``／``.TWO`` 代碼。

兩者都會寫入 ``.cache/universe/<market>.json``（預設快取 24 小時），
任何錯誤都只記 log 並回傳空字典，呼叫端會退回自選股清單，不中斷每日排程。
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import requests
import yfinance as yf

import fetcher

logger = logging.getLogger(__name__)

#: 候選池快取目錄
UNIVERSE_DIR: Path = fetcher.CACHE_DIR / "universe"
#: 候選池快取有效時數（清單一天更新一次就夠）
CACHE_TTL_HOURS: float = 24.0
#: 公開資料端點逾時秒數
REQUEST_TIMEOUT_SECONDS: float = 30.0
#: TWSE 上市公司基本資料（只含代號與名稱，不含價格）
TWSE_LISTED_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"
#: TPEx 上櫃公司基本資料（只含代號與名稱，不含價格）
TPEX_OTC_URL = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"
#: 期交所「股票期貨/股票選擇權 交易標的」頁面（HTML 表格，含證券代號與是否為股票期貨標的）
TW_FUTURES_URL = "https://www.taifex.com.tw/cht/2/stockLists"
#: 個股期貨標的清單的快取鍵（``.cache/universe/tw_futures.json``）
TW_FUTURES_CACHE_KEY = "tw_futures"
#: 美股預設使用的 yfinance screener
US_SCREENERS: tuple[str, ...] = (
    "most_actives",
    "day_gainers",
    "growth_technology_stocks",
    "undervalued_large_caps",
    "small_cap_gainers",
)
#: 每個美股 screener 取幾檔（Yahoo 端上限約 250）
US_SCREEN_COUNT: int = 250
#: 台股預設抓哪些市場
TW_MARKETS: tuple[str, ...] = ("listed", "otc")
#: 台股股票代號（4 碼數字，ETF 為 6 碼含英文字母，會被排除）
TW_CODE_PATTERN = re.compile(r"^\d{4}$")
#: 美股代碼（允許 BRK-B 這類寫法）
US_SYMBOL_PATTERN = re.compile(r"^[A-Z][A-Z0-9.\-]{0,6}$")
#: 請求公開資料端點時使用的 User-Agent
REQUEST_HEADERS: dict[str, str] = {
    "User-Agent": "Mozilla/5.0 (compatible; stock-scanner/1.0)",
    "Accept": "application/json",
}
#: 抓 HTML 頁面（期交所標的清單）時使用的標頭
HTML_HEADERS: dict[str, str] = {
    "User-Agent": "Mozilla/5.0 (compatible; stock-scanner/1.0)",
    "Accept": "text/html,application/xhtml+xml",
}
#: 期交所表格的列與儲存格樣式
_TABLE_ROW_PATTERN = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
_TABLE_CELL_PATTERN = re.compile(r"<td[^>]*>(.*?)</td>", re.S | re.I)
_HTML_TAG_PATTERN = re.compile(r"<[^>]+>")


# ---------------------------------------------------------------------------
# 快取
# ---------------------------------------------------------------------------


def _cache_path(market: str) -> Path:
    """取得候選池快取檔路徑。

    Args:
        market: ``TW`` 或 ``US``。

    Returns:
        快取檔案的完整路徑。
    """
    return UNIVERSE_DIR / f"{str(market).strip().lower()}.json"


def load_cache(market: str, ttl_hours: float = CACHE_TTL_HOURS) -> dict[str, str] | None:
    """讀取候選池快取。

    Args:
        market: ``TW`` 或 ``US``。
        ttl_hours: 快取有效時數。

    Returns:
        仍在有效期內的 ``{代碼: 名稱}``；沒有快取或已過期時回傳 None。
    """
    path = _cache_path(market)
    try:
        if not path.exists():
            return None
        age_hours = (time.time() - path.stat().st_mtime) / 3600.0
        if age_hours > ttl_hours:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # 快取壞掉就當作沒有快取
        logger.warning("讀取候選池快取失敗：%s", exc)
        return None
    if not isinstance(data, dict):
        return None
    return {str(key): str(value) for key, value in data.items() if key}


def cache_status(market: str, ttl_hours: float = CACHE_TTL_HOURS) -> dict[str, Any] | None:
    """回傳候選池快取摘要（供 UI 與 log 顯示「目前幾檔、何時更新」）。

    只看快取檔本身，不會觸發網路下載。

    Args:
        market: ``TW`` 或 ``US``。
        ttl_hours: 快取有效時數（用來判斷是否已過期）。

    Returns:
        ``{"count": 檔數, "updated": "YYYY-MM-DD HH:MM", "stale": 是否已過期}``；
        沒有快取檔或讀取失敗時回傳 None。
    """
    path = _cache_path(market)
    try:
        if not path.exists():
            return None
        mtime = path.stat().st_mtime
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # 快取壞掉就當作沒有快取
        logger.warning("讀取候選池快取摘要失敗：%s", exc)
        return None
    count = len(data) if isinstance(data, dict) else 0
    if not count:
        return None
    age_hours = (time.time() - mtime) / 3600.0
    return {
        "count": count,
        "updated": datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M"),
        "stale": age_hours > ttl_hours,
    }


def save_cache(market: str, items: dict[str, str]) -> bool:
    """寫入候選池快取（失敗僅記 log）。

    Args:
        market: ``TW`` 或 ``US``。
        items: ``{代碼: 名稱}``。

    Returns:
        寫入成功為 True。
    """
    if not items:
        return False
    try:
        UNIVERSE_DIR.mkdir(parents=True, exist_ok=True)
        _cache_path(market).write_text(
            json.dumps(items, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        return True
    except Exception as exc:
        logger.warning("寫入候選池快取失敗：%s", exc)
        return False


# ---------------------------------------------------------------------------
# 解析（純函式，可單元測試）
# ---------------------------------------------------------------------------


def parse_tw_listed(rows: Iterable[dict[str, Any]]) -> dict[str, str]:
    """解析 TWSE「上市公司基本資料」。

    Args:
        rows: OpenAPI 回傳的列（每列含 ``公司代號`` 與 ``公司簡稱``）。

    Returns:
        ``{代號.TW: 簡稱}``，只保留 4 碼股票代號。
    """
    result: dict[str, str] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        code = str(row.get("公司代號", "")).strip()
        if not TW_CODE_PATTERN.match(code):
            continue
        name = str(row.get("公司簡稱", "")).strip() or code
        result[f"{code}.TW"] = name
    return result


def parse_tw_otc(rows: Iterable[dict[str, Any]]) -> dict[str, str]:
    """解析 TPEx「上櫃公司基本資料」。

    Args:
        rows: OpenAPI 回傳的列（每列含 ``SecuritiesCompanyCode`` 與 ``CompanyAbbreviation``）。

    Returns:
        ``{代號.TWO: 簡稱}``，只保留 4 碼股票代號。
    """
    result: dict[str, str] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        code = str(row.get("SecuritiesCompanyCode", "")).strip()
        if not TW_CODE_PATTERN.match(code):
            continue
        name = str(row.get("CompanyAbbreviation", "")).strip() or str(
            row.get("CompanyName", "")
        ).strip() or code
        result[f"{code}.TWO"] = name
    return result


def parse_us_quotes(quotes: Iterable[dict[str, Any]]) -> dict[str, str]:
    """解析 ``yf.screen`` 回傳的 quotes。

    Args:
        quotes: ``screen`` 結果的 ``quotes`` 清單。

    Returns:
        ``{代碼: 名稱}``，只保留 ``quoteType == "EQUITY"`` 且代碼格式合理的標的。
    """
    result: dict[str, str] = {}
    for quote in quotes or []:
        if not isinstance(quote, dict):
            continue
        symbol = str(quote.get("symbol", "")).strip().upper()
        if not US_SYMBOL_PATTERN.match(symbol):
            continue
        quote_type = str(quote.get("quoteType", "EQUITY")).strip().upper()
        if quote_type != "EQUITY":
            continue
        name = str(quote.get("shortName") or quote.get("longName") or "").strip() or symbol
        result.setdefault(symbol, name)
    return result


def _cell_text(html: str) -> str:
    """把表格儲存格內的 HTML 去掉標籤與多餘空白。"""
    return re.sub(r"\s+", "", _HTML_TAG_PATTERN.sub("", html or ""))


def parse_tw_stock_futures(html: str) -> dict[str, str]:
    """解析期交所「股票期貨/股票選擇權 交易標的」頁面。

    表格欄位（依頁面順序）：商品代碼、標的公司、證券代號、標的證券簡稱、
    是否為股票期貨標的、是否為股票選擇權標的、是否為股票選擇權週契約標的、
    上市普通股標的證券、上櫃普通股標的證券、上市ETF標的證券、上櫃ETF標的證券、…

    只保留「是股票期貨標的」且為上市／上櫃普通股或 ETF 標的的 4 碼證券代號，
    並依上市／上櫃欄位組出 ``.TW``／``.TWO`` 代碼（代號在兩邊可能重複，不能只用 4 碼比對）。

    Args:
        html: 期交所標的清單頁面的 HTML。

    Returns:
        ``{代碼: 標的證券簡稱}``，例如 ``{"2330.TW": "台積電", "6488.TWO": "環球晶"}``。
    """
    result: dict[str, str] = {}
    if not html:
        return result
    for row in _TABLE_ROW_PATTERN.findall(html):
        cells = [_cell_text(cell) for cell in _TABLE_CELL_PATTERN.findall(row)]
        if len(cells) < 11:
            continue
        code = cells[2]
        if not TW_CODE_PATTERN.match(code):
            continue
        if "是股票期貨標的" not in cells[4]:
            continue
        suffix = ""
        if "是上市普通股標的證券" in cells[7] or "是上市ETF標的證券" in cells[9]:
            suffix = ".TW"
        elif "是上櫃普通股標的證券" in cells[8] or "是上櫃ETF標的證券" in cells[10]:
            suffix = ".TWO"
        if not suffix:
            continue
        result.setdefault(f"{code}{suffix}", cells[3] or code)
    return result


# ---------------------------------------------------------------------------
# 抓取
# ---------------------------------------------------------------------------


def _get_json(url: str) -> Any:
    """向公開資料端點取得 JSON。

    Args:
        url: 資料端點網址。

    Returns:
        解析後的 JSON；任何錯誤回傳 None。
    """
    try:
        response = requests.get(url, timeout=REQUEST_TIMEOUT_SECONDS, headers=REQUEST_HEADERS)
        response.raise_for_status()
        return response.json()
    except Exception as exc:
        logger.warning("取得 %s 失敗：%s", url, exc)
        return None


def fetch_tw_universe(
    markets: Iterable[str] = TW_MARKETS,
    use_cache: bool = True,
    ttl_hours: float = CACHE_TTL_HOURS,
) -> dict[str, str]:
    """取得台股全市場代號清單（上市＋上櫃 4 碼股票）。

    Args:
        markets: 要抓的市場，``listed``（上市）／``otc``（上櫃）。
        use_cache: 是否使用候選池快取。
        ttl_hours: 快取有效時數。

    Returns:
        ``{代碼: 名稱}``；全部失敗時回傳空字典。
    """
    if use_cache:
        cached = load_cache("tw", ttl_hours)
        if cached:
            logger.info("台股候選池：使用快取 %d 檔", len(cached))
            return cached

    items: dict[str, str] = {}
    for market in (str(item).strip().lower() for item in markets):
        if market == "listed":
            parsed = parse_tw_listed(_get_json(TWSE_LISTED_URL) or [])
        elif market == "otc":
            parsed = parse_tw_otc(_get_json(TPEX_OTC_URL) or [])
        else:
            logger.warning("未知的台股候選池市場：%s", market)
            continue
        logger.info("台股候選池（%s）：%d 檔", market, len(parsed))
        for symbol, name in parsed.items():
            items.setdefault(symbol, name)

    if items:
        save_cache("tw", items)
    return items


def fetch_us_universe(
    screeners: Iterable[str] = US_SCREENERS,
    count: int = US_SCREEN_COUNT,
    use_cache: bool = True,
    ttl_hours: float = CACHE_TTL_HOURS,
) -> dict[str, str]:
    """取得美股熱門／強勢候選池（使用 yfinance 內建 screener）。

    Args:
        screeners: 要查詢的 screener 名稱清單（見 ``yfinance.screener``）。
        count: 每個 screener 取幾檔（Yahoo 端上限約 250）。
        use_cache: 是否使用候選池快取。
        ttl_hours: 快取有效時數。

    Returns:
        ``{代碼: 名稱}``；全部失敗時回傳空字典。
    """
    if use_cache:
        cached = load_cache("us", ttl_hours)
        if cached:
            logger.info("美股候選池：使用快取 %d 檔", len(cached))
            return cached

    items: dict[str, str] = {}
    for name in screeners:
        try:
            result = yf.screen(name, count=int(count)) or {}
        except Exception as exc:  # 單一 screener 失敗不影響其他 screener
            logger.warning("yfinance screener「%s」失敗：%s", name, exc)
            continue
        found = parse_us_quotes(result.get("quotes") or [])
        logger.info("yfinance screener「%s」：%d 檔", name, len(found))
        for symbol, label in found.items():
            items.setdefault(symbol, label)

    if items:
        save_cache("us", items)
    return items


def load_tw_stock_futures(
    use_cache: bool = True,
    ttl_hours: float = CACHE_TTL_HOURS,
) -> dict[str, str]:
    """取得台股個股期貨標的清單（期交所股票期貨標的）。

    只抓「標的清單」本身（代號與簡稱），不含任何價格資料；成功後寫入
    ``.cache/universe/tw_futures.json``（預設快取 24 小時）。
    下載或解析失敗時會退回舊快取；完全沒有資料時回傳空字典，不中斷選股流程。

    Args:
        use_cache: 是否使用快取。
        ttl_hours: 快取有效時數。

    Returns:
        ``{代碼: 標的證券簡稱}``（代碼含 ``.TW``／``.TWO``）；失敗時回傳空字典。
    """
    if use_cache:
        cached = load_cache(TW_FUTURES_CACHE_KEY, ttl_hours)
        if cached:
            logger.info("個股期貨標的：使用快取 %d 檔", len(cached))
            return cached

    try:
        response = requests.get(
            TW_FUTURES_URL,
            timeout=REQUEST_TIMEOUT_SECONDS,
            headers=HTML_HEADERS,
        )
        response.raise_for_status()
        items = parse_tw_stock_futures(response.content.decode("utf-8", errors="replace"))
        if items:
            save_cache(TW_FUTURES_CACHE_KEY, items)
            logger.info("個股期貨標的：期交所清單 %d 檔", len(items))
            return items
        logger.warning("期交所個股期貨標的清單解析結果為空")
    except Exception as exc:  # 外部資料失敗不影響選股
        logger.warning("取得期交所個股期貨標的清單失敗：%s", exc)

    stale = load_cache(TW_FUTURES_CACHE_KEY, ttl_hours=1e9)
    return stale or {}


def get_universe(
    market: str,
    config: dict[str, Any] | None = None,
    force: bool = False,
) -> dict[str, str]:
    """依設定取得指定市場的候選池清單。

    Args:
        market: ``TW`` 或 ``US``。
        config: 設定檔 ``universe`` 區塊（可省略，全部使用預設值）。
        force: True 時忽略（未過期的）快取，強制重新下載清單。

    Returns:
        ``{代碼: 名稱}``；不支援或失敗時回傳空字典。
    """
    settings = config if isinstance(config, dict) else {}
    ttl_hours = float(settings.get("cache_hours", CACHE_TTL_HOURS) or CACHE_TTL_HOURS)
    key = str(market).strip().upper()

    if key == "US":
        screeners = tuple(settings.get("us_screeners") or US_SCREENERS)
        count = int(settings.get("us_screen_count") or US_SCREEN_COUNT)
        return fetch_us_universe(screeners, count, use_cache=not force, ttl_hours=ttl_hours)
    if key == "TW":
        markets = tuple(settings.get("tw_markets") or TW_MARKETS)
        return fetch_tw_universe(markets, use_cache=not force, ttl_hours=ttl_hours)

    logger.warning("不支援的候選池市場：%s", market)
    return {}
