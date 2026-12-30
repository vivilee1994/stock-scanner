"""TW stock / US stock screener｜技術面多空選股邏輯（純 Boolean 條件，不使用任何 AI 判斷）。

本模組完全依照 ``.clinerules/01-project-rules.md`` 實作：
- 數據源只用 yfinance（透過 fetcher.py）。
- ADX(14) > 20 是所有信號的必備條件，不滿足直接不輸出。
- 流動性門檻：台股 20 日均成交金額 ≥ 5000 萬台幣、美股 20 日均美元成交額 ≥ 2000 萬美元。
- 台股均線體系 5/10/20/60；美股均線體系 5/10/20 排列 ＋ MA50（季線）為多空分界 ＋
  MA200（年線）為趨勢分類的長期濾網（朱家泓邏輯的美股版）。
- 六大分類（多空對等）：多頭排列、低檔起漲、回後買上漲、空頭排列、月線壓力、高檔起跌。
- 多方訊號需再通過 ``pipeline.py`` 的朱家泓 7 步進場檢核（決策為 GO 或 等待）才輸出；
  空方訊號不套用 7 步（該流程是進場做多流程）。
- 候選標籤：隔日沖候選、當沖候選（做多）、當沖候選（做空）。
- 掃描範圍＝自選股清單 ∪ 候選池（``universe.py``），候選池預設開啟、可用 ``--universe off`` 關閉；
  輸出以 ``universe.top_n`` 截取（``--top`` 可覆蓋）。

模組同時提供命令列入口（GitHub Actions 每日定時任務使用）：
    python screener.py --market tw
    python screener.py --market us --no-push
    python screener.py --market us --universe off --top 10
"""

from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pandas as pd
import yaml

import fetcher
import indicators
import notifier
import pipeline
import universe

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 市場與分類常數
# ---------------------------------------------------------------------------

MARKET_TW = "TW"
MARKET_US = "US"
MARKET_LABELS: dict[str, str] = {MARKET_TW: "台股", MARKET_US: "美股"}

CATEGORY_BULL_ALIGN = "多頭排列"
CATEGORY_BOTTOM_RISE = "低檔起漲"
CATEGORY_PULLBACK_BUY = "回後買上漲"
CATEGORY_BEAR_ALIGN = "空頭排列"
CATEGORY_MONTHLY_PRESSURE = "月線壓力"
CATEGORY_HIGH_BREAK_DOWN = "高檔起跌"

#: 六大分類（順序即為頁面與推播的顯示順序：先多方後空方）
CATEGORIES: tuple[str, ...] = (
    CATEGORY_BULL_ALIGN,
    CATEGORY_BOTTOM_RISE,
    CATEGORY_PULLBACK_BUY,
    CATEGORY_BEAR_ALIGN,
    CATEGORY_MONTHLY_PRESSURE,
    CATEGORY_HIGH_BREAK_DOWN,
)
#: 多方分類
BULL_CATEGORIES: tuple[str, ...] = (
    CATEGORY_BULL_ALIGN,
    CATEGORY_BOTTOM_RISE,
    CATEGORY_PULLBACK_BUY,
)
#: 空方分類
BEAR_CATEGORIES: tuple[str, ...] = (
    CATEGORY_BEAR_ALIGN,
    CATEGORY_MONTHLY_PRESSURE,
    CATEGORY_HIGH_BREAK_DOWN,
)

#: 候選標籤文字（規則定義）
TAG_NEXT_DAY = "隔日沖候選"
TAG_DAYTRADE_LONG = "當沖候選（做多）"
TAG_DAYTRADE_SHORT = "當沖候選（做空）"

#: 多方訊號要求的 7 步進場檢核決策（朱家泓 7 步是做多流程，故僅套用於多方）
PIPELINE_REQUIRED_DECISIONS: tuple[str, ...] = (pipeline.DECISION_GO, pipeline.DECISION_WAIT)

#: 台北時區（台灣無夏令時間，固定 UTC+8）
try:
    TAIPEI_TZ = ZoneInfo("Asia/Taipei")
except ZoneInfoNotFoundError:  # 極少數環境沒有 tzdata 時退回固定時差
    TAIPEI_TZ = timezone(timedelta(hours=8))


# ---------------------------------------------------------------------------
# 市場參數設定
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MarketConfig:
    """單一市場的選股參數。

    所有門檻集中在此，調整時請同步更新 ``.clinerules/01-project-rules.md``
    的「實作備註」與 README。

    Attributes:
        market: 市場代碼（``TW`` 或 ``US``）。
        ma_periods: 要計算的均線週期。
        align_mas: 多頭／空頭排列的三條均線（由快到慢）。
        slope_mas: 需要檢查斜率方向的均線週期。
        support_ma: 回檔支撐／月線壓力使用的均線（台股 MA20、美股 MA50）。
        long_ma: 長均線（台股 MA60、美股 MA200）。
        compress_mas: 低檔起漲要壓縮的均線群（僅台股使用）。
        bottom_mode: 低檔起漲型態，``compress``（台股均線壓縮）或 ``turn_up``（美股走平轉上）。
        turns_up_ma: ``turn_up`` 模式使用的均線（美股 MA20）。
        turn_up_lookback: ``turn_up`` 模式比對「先前斜率」的回看日數。
        min_turnover: 20 日均成交金額門檻（台股為台幣、美股為美元）。
        min_price: 股價下限（必備條件：台股 > 10 元、美股 > 5 美元）。
        max_rise_from_low: 7 步檢核步驟 2 的「距近 60 日低點漲幅」上限（台股 0.45、美股 0.50）。
        volume_breakout_move_min: 爆量突破的漲幅門檻（3%）。
        volume_breakout_vol_mult: 爆量突破的量能倍數門檻（20 日均量 2 倍）。
        adx_threshold: ADX 門檻（規則：> 20）。
        compress_width_max: 均線壓縮最大寬度（6%）。
        breakout_vol_mult: 突破量能倍數（1.5 倍 20 日均量）。
        pullback_vol_mult: 回後買上漲的量能倍數（1.2 倍回檔均量）。
        pullback_window: 回檔觀察期（交易日）。
        pullback_lookback: 前低參考區間（交易日）。
        support_tolerance: 回檔守均線的容忍比例（1%）。
        move_min: 美股回後買上漲的漲幅門檻（2%）。
        touch_window: 月線壓力「近 N 日內觸及」的窗口。
        touch_tolerance: 觸及均線後未大幅突破的容忍比例（3%）。
        high_window: 高檔起跌的「20 日高」區間。
        high_recent: 20 日高必須出現在近 N 日內（不含今日）。
        tag_move_min: 當沖候選的漲跌幅門檻（2%）。
        tag_volume_mult: 當沖候選（做多）的量能倍數門檻（1.5 倍均量）。
        tag_volume_expand: 當沖候選（做空）量放大門檻（相對前一日量 1.2 倍）。
        squeeze_lookback: 布林收斂觀察期（80 日，對齊 tw-stock-radar）。
        squeeze_pct: 前一日布林寬度在近 80 日的低標分位（0.2 代表最低 20%）。
        squeeze_vol_mult: 布林收斂突破的主力攻擊量倍數（1.5 倍前 20 日均量）。
        squeeze_close_pos: 突破 K 棒的收盤位置門檻（0.7 代表收在當日高檔 30% 區）。
        squeeze_first_breakout_lookback: 首根突破的回看日數（近 N 日不得已收盤突破上軌）。
        long_ma_filter: 趨勢分類（多頭排列／空頭排列）是否加上 ``long_ma`` 年線濾網（美股 True）。
        pipeline_gate: 多方訊號是否需通過 7 步進場檢核（``pipeline.py``）才輸出。
    """

    market: str
    ma_periods: tuple[int, ...]
    align_mas: tuple[int, int, int]
    slope_mas: tuple[int, ...]
    support_ma: int
    long_ma: int
    compress_mas: tuple[int, ...]
    bottom_mode: str = "compress"
    turns_up_ma: int = 20
    turn_up_lookback: int = 3
    min_turnover: float = 0.0
    min_price: float = 0.0
    max_rise_from_low: float = 0.5
    volume_breakout_move_min: float = 3.0
    volume_breakout_vol_mult: float = 2.0
    adx_threshold: float = 20.0
    compress_width_max: float = 0.06
    breakout_vol_mult: float = 1.5
    pullback_vol_mult: float = 1.2
    pullback_window: int = 5
    pullback_lookback: int = 20
    support_tolerance: float = 0.01
    move_min: float = 2.0
    touch_window: int = 5
    touch_tolerance: float = 0.03
    high_window: int = 20
    high_recent: int = 3
    tag_move_min: float = 2.0
    tag_volume_mult: float = 1.5
    tag_volume_expand: float = 1.2
    squeeze_lookback: int = 80
    squeeze_pct: float = 0.2
    squeeze_vol_mult: float = 1.5
    squeeze_close_pos: float = 0.7
    squeeze_first_breakout_lookback: int = 5
    long_ma_filter: bool = False
    pipeline_gate: bool = True

    @property
    def min_bars(self) -> int:
        """計算所有指標所需的最少 K 棒數量。"""
        longest = max(self.ma_periods)
        return longest + indicators.SLOPE_WINDOW + indicators.ADX_PERIOD + 5


#: 台股參數：均線 5/10/20/60，流動性門檻 5000 萬台幣、股價 > 10 元
TW_CONFIG = MarketConfig(
    market=MARKET_TW,
    ma_periods=(5, 10, 20, 60),
    align_mas=(5, 10, 20),
    slope_mas=(20,),
    support_ma=20,
    long_ma=60,
    compress_mas=(5, 10, 20, 60),
    bottom_mode="compress",
    min_turnover=50_000_000.0,
    min_price=10.0,
    max_rise_from_low=0.45,
)

#: 美股參數：均線 5/10/20 排列、MA50（季線）多空分界、MA200 年線濾網，
#: 流動性門檻 2000 萬美元、股價 > 5 美元
US_CONFIG = MarketConfig(
    market=MARKET_US,
    ma_periods=(5, 10, 20, 50, 200),
    align_mas=(5, 10, 20),
    slope_mas=(20,),
    support_ma=50,
    long_ma=200,
    compress_mas=(),
    bottom_mode="turn_up",
    turns_up_ma=20,
    min_turnover=20_000_000.0,
    min_price=5.0,
    max_rise_from_low=0.50,
    long_ma_filter=True,
)

#: 市場代碼 → 參數
CONFIGS: dict[str, MarketConfig] = {MARKET_TW: TW_CONFIG, MARKET_US: US_CONFIG}


def get_config(market: str) -> MarketConfig:
    """取得市場參數設定。

    Args:
        market: ``TW`` 或 ``US``（大小寫不拘）。

    Returns:
        對應的 :class:`MarketConfig`。

    Raises:
        ValueError: 市場代碼不合法時。
    """
    key = str(market).strip().upper()
    if key not in CONFIGS:
        raise ValueError(f"不支援的市場代碼：{market}")
    return CONFIGS[key]


def normalize_symbol(symbol: str, market: str) -> str:
    """正規化股票代碼。

    台股若未帶後綴，預設加上 ``.TW``（上市）；上櫃請自行輸入 ``.TWO``。
    美股直接轉大寫。例如：``2330`` → ``2330.TW``、``aapl`` → ``AAPL``。

    Args:
        symbol: 使用者輸入的股票代碼。
        market: ``TW`` 或 ``US``。

    Returns:
        正規化後的代碼。
    """
    text = str(symbol).strip().upper().replace(" ", "")
    if not text:
        return ""
    if str(market).strip().upper() == MARKET_TW and not text.endswith((".TW", ".TWO")):
        text = f"{text}.TW"
    return text


# ---------------------------------------------------------------------------
# 選股結果資料結構
# ---------------------------------------------------------------------------


@dataclass
class Signal:
    """一檔股票符合某一分類的選股結果。

    Attributes:
        symbol: 股票代碼（台股含 ``.TW``／``.TWO``）。
        name: 股票名稱（查不到時與代碼相同）。
        market: 市場代碼（``TW``／``US``）。
        category: 六大分類之一。
        close: 收盤價。
        change_pct: 當日漲跌幅（%）。
        adx: ADX(14) 數值。
        vol_mult: 量能倍數（今日量 / 20 日均量）。
        triggers: 觸發條件明細（繁體中文，逐條列出）。
        tags: 候選標籤清單。
        pipeline_decision: 7 步進場檢核決策（``GO``／``等待``，空方不適用時為空字串）。
        pipeline_score: 7 步進場檢核評分（0～100，空方為 0）。
        has_futures: 是否為期交所個股期貨標的（台股才有，美股固定 False）。
    """

    symbol: str
    name: str
    market: str
    category: str
    close: float
    change_pct: float
    adx: float
    vol_mult: float
    triggers: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    pipeline_decision: str = ""
    pipeline_score: int = 0
    has_futures: bool = False

    @property
    def direction(self) -> str:
        """訊號方向：``多方`` 或 ``空方``。"""
        return "多方" if self.category in BULL_CATEGORIES else "空方"

    def as_dict(self) -> dict[str, Any]:
        """轉為字典（提供 Streamlit 快取與表格使用）。

        Returns:
            包含所有欄位與 ``direction``、``market_label`` 的字典。
        """
        data = asdict(self)
        data["direction"] = self.direction
        data["market_label"] = MARKET_LABELS.get(self.market, self.market)
        return data


# ---------------------------------------------------------------------------
# 六大分類判斷函式
# 每個函式回傳「已滿足的觸發條件」文字清單；空清單代表不符合該分類。
# ---------------------------------------------------------------------------


def _value(df: pd.DataFrame, column: str, offset: int = -1) -> float:
    """安全取出 DataFrame 某一欄位的數值。

    Args:
        df: 已計算指標的 DataFrame。
        column: 欄位名稱。
        offset: ``iloc`` 位移，預設 -1（最新一根 K 棒）。

    Returns:
        浮點數值；欄位不存在、資料不足或值為 NaN 時回傳 nan。
    """
    if column not in df.columns or len(df) < abs(offset):
        return float("nan")
    try:
        return float(df[column].iloc[offset])
    except (TypeError, ValueError):
        return float("nan")


def _all_true(conditions: Sequence[tuple[str, bool]]) -> list[str]:
    """全部條件皆成立時回傳條件文字清單，否則回傳空清單。

    Args:
        conditions: ``(條件文字, 是否成立)`` 的清單。

    Returns:
        全部成立時的條件文字清單；任一條件不成立時為空清單。
    """
    if all(bool(ok) for _, ok in conditions):
        return [label for label, _ in conditions]
    return []


def check_bull_alignment(df: pd.DataFrame, cfg: MarketConfig) -> list[str]:
    """多方「多頭排列」：均線多頭排列、收盤站上支撐均線、均線斜率為正。

    Args:
        df: 已計算指標的 DataFrame。
        cfg: 市場參數。

    Returns:
        觸發條件清單；不符合時為空清單。
    """
    fast, mid, slow = cfg.align_mas
    close = _value(df, "close")
    ma_fast, ma_mid, ma_slow = _value(df, f"ma{fast}"), _value(df, f"ma{mid}"), _value(df, f"ma{slow}")
    support = _value(df, f"ma{cfg.support_ma}")
    slope_ok = all(_value(df, f"slope_ma{period}") > 0.0 for period in cfg.slope_mas)
    if len(cfg.slope_mas) == 1:
        slope_label = f"MA{cfg.slope_mas[0]}斜率正（{_value(df, f'slope_ma{cfg.slope_mas[0]}'):.2f}%/日）"
    else:
        slope_label = "三條均線斜率皆為正"
    conditions: list[tuple[str, bool]] = [
        (f"MA{fast}>MA{mid}>MA{slow}", ma_fast > ma_mid > ma_slow),
        (f"收盤{close:.2f}>MA{cfg.support_ma}{support:.2f}", close > support),
        (slope_label, slope_ok),
    ]
    if cfg.long_ma_filter:  # 美股：朱家泓年線長期濾網
        long_ma = _value(df, f"ma{cfg.long_ma}")
        conditions.append((f"收盤{close:.2f}>MA{cfg.long_ma}年線{long_ma:.2f}", close > long_ma))
    return _all_true(conditions)


def check_bear_alignment(df: pd.DataFrame, cfg: MarketConfig) -> list[str]:
    """空方「空頭排列」：均線空頭排列、收盤跌破支撐均線、均線斜率為負。

    Args:
        df: 已計算指標的 DataFrame。
        cfg: 市場參數。

    Returns:
        觸發條件清單；不符合時為空清單。
    """
    fast, mid, slow = cfg.align_mas
    close = _value(df, "close")
    ma_fast, ma_mid, ma_slow = _value(df, f"ma{fast}"), _value(df, f"ma{mid}"), _value(df, f"ma{slow}")
    support = _value(df, f"ma{cfg.support_ma}")
    slope_ok = all(_value(df, f"slope_ma{period}") < 0.0 for period in cfg.slope_mas)
    if len(cfg.slope_mas) == 1:
        slope_label = f"MA{cfg.slope_mas[0]}斜率負（{_value(df, f'slope_ma{cfg.slope_mas[0]}'):.2f}%/日）"
    else:
        slope_label = "三條均線斜率皆為負"
    conditions: list[tuple[str, bool]] = [
        (f"MA{fast}<MA{mid}<MA{slow}", ma_fast < ma_mid < ma_slow),
        (f"收盤{close:.2f}<MA{cfg.support_ma}{support:.2f}", close < support),
        (slope_label, slope_ok),
    ]
    if cfg.long_ma_filter:  # 美股：朱家泓年線長期濾網（空方反向）
        long_ma = _value(df, f"ma{cfg.long_ma}")
        conditions.append((f"收盤{close:.2f}<MA{cfg.long_ma}年線{long_ma:.2f}", close < long_ma))
    return _all_true(conditions)


def check_bottom_rise(df: pd.DataFrame, cfg: MarketConfig) -> list[str]:
    """多方「低檔起漲」。

    台股：MA5/10/20/60 四線寬度 ≤ 6%、收盤站上全部均線、量 > 20 日均量 1.5 倍。
    美股：MA20 走平轉上、MA5 > MA10、收盤站上 MA50、量 > 20 日均量 1.5 倍。

    Args:
        df: 已計算指標的 DataFrame。
        cfg: 市場參數。

    Returns:
        觸發條件清單；不符合時為空清單。
    """
    close = _value(df, "close")
    vol_mult = _value(df, "vol_mult")
    vol_label = f"量能{vol_mult:.2f}倍>{cfg.breakout_vol_mult:.1f}倍均量"
    vol_ok = vol_mult > cfg.breakout_vol_mult

    if cfg.bottom_mode == "compress":
        periods = cfg.compress_mas
        mas = [_value(df, f"ma{period}") for period in periods]
        if not mas or any(pd.isna(value) for value in mas) or min(mas) <= 0.0:
            return []
        width = (max(mas) - min(mas)) / min(mas)
        joined = "/".join(str(period) for period in periods)
        return _all_true(
            [
                (
                    f"MA{joined}四線寬度{width * 100:.1f}%≤{cfg.compress_width_max * 100:.0f}%",
                    width <= cfg.compress_width_max,
                ),
                (f"收盤{close:.2f}站上MA{joined}全部均線", close > max(mas)),
                (vol_label, vol_ok),
            ]
        )

    # 美股：MA20 走平轉上 + 短均線確認（MA5 > MA10）
    ma_period = cfg.turns_up_ma
    slope_now = _value(df, f"slope_ma{ma_period}")
    slope_prev = _value(df, f"slope_ma{ma_period}", -(cfg.turn_up_lookback + 1))
    support = _value(df, f"ma{cfg.support_ma}")
    fast, mid, _slow = cfg.align_mas
    ma_fast, ma_mid = _value(df, f"ma{fast}"), _value(df, f"ma{mid}")
    return _all_true(
        [
            (
                f"MA{ma_period}走平轉上（斜率{slope_prev:.2f}%→{slope_now:.2f}%/日）",
                slope_now > 0.0 and slope_prev <= 0.0,
            ),
            (f"MA{fast}>MA{mid}（{ma_fast:.2f}>{ma_mid:.2f}）", ma_fast > ma_mid),
            (f"收盤{close:.2f}站上MA{cfg.support_ma}{support:.2f}", close > support),
            (vol_label, vol_ok),
        ]
    )


def check_pullback_buy(df: pd.DataFrame, cfg: MarketConfig) -> list[str]:
    """多方「回後買上漲」。

    共同條件：回檔守支撐均線且不破前低、縮量回檔、量 > 回檔均量 1.2 倍。
    台股再加：紅K 收復 MA5、突破前日高。
    美股再加：收盤 > 前日高、漲幅 > 2%、收盤 > MA5。

    Args:
        df: 已計算指標的 DataFrame。
        cfg: 市場參數。

    Returns:
        觸發條件清單；不符合時為空清單。
    """
    window = cfg.pullback_window
    if len(df) < window + cfg.pullback_lookback + 2:
        return []

    support_period = cfg.support_ma
    support_series = df[f"ma{support_period}"].iloc[-window:]
    low_series = df["low"].iloc[-window:]
    prior_lows = df["low"].iloc[-(window + cfg.pullback_lookback) : -window]
    if support_series.isna().any() or prior_lows.empty:
        return []

    hold_support = float(low_series.min()) >= float(support_series.min()) * (1.0 - cfg.support_tolerance)
    prior_low = float(prior_lows.min())
    not_break_prior_low = float(low_series.min()) > prior_low

    vol_ma20 = _value(df, "vol_ma20")
    pullback_volume = float(df["volume"].iloc[-(window + 1) : -1].mean())
    if vol_ma20 <= 0.0 or pullback_volume <= 0.0 or pd.isna(vol_ma20):
        return []
    shrink_volume = pullback_volume < vol_ma20

    close = _value(df, "close")
    prev_high = _value(df, "high", -2)
    volume = _value(df, "volume")
    volume_ok = volume > pullback_volume * cfg.pullback_vol_mult

    conditions: list[tuple[str, bool]] = [
        (
            f"回檔守MA{support_period}且不破前低{prior_low:.2f}",
            hold_support and not_break_prior_low,
        ),
        (
            f"縮量回檔（回檔均量為20日均量的{pullback_volume / vol_ma20 * 100:.0f}%）",
            shrink_volume,
        ),
    ]

    if cfg.market == MARKET_TW:
        fast_ma_today = _value(df, f"ma{cfg.align_mas[0]}")
        fast_ma_prev = _value(df, f"ma{cfg.align_mas[0]}", -2)
        prev_close = _value(df, "close", -2)
        red_k = close > _value(df, "open") and close > fast_ma_today and prev_close <= fast_ma_prev
        conditions.append((f"紅K收復MA{cfg.align_mas[0]}（收盤{close:.2f}）", red_k))
        conditions.append((f"突破前日高{prev_high:.2f}", close > prev_high))
    else:
        change_pct = _value(df, "change_pct")
        fast_ma = _value(df, f"ma{cfg.align_mas[0]}")
        conditions.append((f"收盤{close:.2f}>前日高{prev_high:.2f}", close > prev_high))
        conditions.append((f"漲幅{change_pct:.2f}%>{cfg.move_min:.0f}%", change_pct > cfg.move_min))
        conditions.append((f"收盤{close:.2f}>MA{cfg.align_mas[0]}{fast_ma:.2f}", close > fast_ma))

    conditions.append(
        (
            f"量{pullback_volume * cfg.pullback_vol_mult:.0f}→{volume:.0f}（>回檔均量{cfg.pullback_vol_mult:.1f}倍）",
            volume_ok,
        )
    )
    return _all_true(conditions)


def check_monthly_pressure(df: pd.DataFrame, cfg: MarketConfig) -> list[str]:
    """空方「月線壓力」：反彈觸及支撐均線受阻，且量 < 20 日均量。

    台股以 MA20 為月線、美股以 MA50 為支撐均線。

    Args:
        df: 已計算指標的 DataFrame。
        cfg: 市場參數。

    Returns:
        觸發條件清單；不符合時為空清單。
    """
    window = cfg.touch_window
    if len(df) < window + 1:
        return []
    support_period = cfg.support_ma
    support_series = df[f"ma{support_period}"].iloc[-window:]
    high_series = df["high"].iloc[-window:]
    if support_series.isna().any():
        return []

    touched = bool((high_series >= support_series).any())
    not_broken_above = bool((high_series <= support_series * (1.0 + cfg.touch_tolerance)).all())
    close = _value(df, "close")
    support_now = _value(df, f"ma{support_period}")
    below_now = close < support_now

    vol_mult = _value(df, "vol_mult")
    volume_shrink = _value(df, "volume") < _value(df, "vol_ma20")

    return _all_true(
        [
            (
                f"反彈觸及MA{support_period}{support_now:.2f}受阻（收盤{close:.2f}未站上）",
                touched and not_broken_above and below_now,
            ),
            (f"量能{vol_mult:.2f}倍<20日均量", volume_shrink),
        ]
    )


def check_high_break_down(df: pd.DataFrame, cfg: MarketConfig) -> list[str]:
    """空方「高檔起跌」：創 20 日高後收盤跌破前日低，且量 > 20 日均量 1.5 倍。

    Args:
        df: 已計算指標的 DataFrame。
        cfg: 市場參數。

    Returns:
        觸發條件清單；不符合時為空清單。
    """
    window = cfg.high_window
    recent = cfg.high_recent
    if len(df) < window + recent + 1:
        return []

    recent_highs = df["high"].iloc[-(recent + 1) : -1]
    window_highs = df["high"].iloc[-(window + 1) : -1]
    if recent_highs.empty or window_highs.empty:
        return []

    made_high = float(recent_highs.max()) >= float(window_highs.max()) - 1e-9
    close = _value(df, "close")
    prev_low = _value(df, "low", -2)
    vol_mult = _value(df, "vol_mult")

    return _all_true(
        [
            (
                f"近{recent}日創{window}日高後收盤{close:.2f}跌破前日低{prev_low:.2f}",
                made_high and close < prev_low,
            ),
            (f"量能{vol_mult:.2f}倍>{cfg.breakout_vol_mult:.1f}倍均量", vol_mult > cfg.breakout_vol_mult),
        ]
    )


#: 分類 → 判斷函式
CATEGORY_CHECKERS: dict[str, Callable[[pd.DataFrame, MarketConfig], list[str]]] = {
    CATEGORY_BULL_ALIGN: check_bull_alignment,
    CATEGORY_BOTTOM_RISE: check_bottom_rise,
    CATEGORY_PULLBACK_BUY: check_pullback_buy,
    CATEGORY_BEAR_ALIGN: check_bear_alignment,
    CATEGORY_MONTHLY_PRESSURE: check_monthly_pressure,
    CATEGORY_HIGH_BREAK_DOWN: check_high_break_down,
}


# ---------------------------------------------------------------------------
# 候選標籤
# ---------------------------------------------------------------------------


def is_bollinger_squeeze_breakout(df: pd.DataFrame, cfg: MarketConfig) -> bool:
    """判斷是否為「布林收斂突破」（條件對齊 b9007082-cell/tw-stock-radar）。

    需同時滿足：
    1. **前一日**布林寬度位於近 ``squeeze_lookback``（80）日的低標分位
       ``squeeze_pct``（20%）以內（以前一日寬度排名，非今日）。
    2. **首根**收盤突破：今日收盤 > 布林上軌、今日收盤 > 前一日最高價、
       前一日收盤仍在上軌之內，且近 ``squeeze_first_breakout_lookback``（5）日
       沒有其他收盤突破上軌。
    3. **主力攻擊量**：今日量 ≥ ``squeeze_vol_mult``（1.5）倍「前 20 日均量」、
       收紅 K、且收盤位置（收盤在當日高低區間的位置）≥ ``squeeze_close_pos``（0.7）。

    Args:
        df: 已計算指標的 DataFrame。
        cfg: 市場參數。

    Returns:
        符合時為 True。
    """
    lookback = cfg.squeeze_lookback
    if len(df) < lookback + 1:
        return False

    previous_widths = df["bb_width"].iloc[-lookback - 1 : -1].dropna()
    previous_width = _value(df, "bb_width", -2)
    if previous_widths.empty or pd.isna(previous_width):
        return False
    narrower = int((previous_widths <= previous_width).sum())
    if narrower / len(previous_widths) > cfg.squeeze_pct:
        return False

    close = _value(df, "close")
    upper = _value(df, "bb_upper")
    prev_close = _value(df, "close", -2)
    prev_upper = _value(df, "bb_upper", -2)
    prev_high = _value(df, "high", -2)
    if pd.isna(close) or pd.isna(upper):
        return False
    if not (close > upper and close > prev_high and prev_close <= prev_upper):
        return False

    recent = df.iloc[-(cfg.squeeze_first_breakout_lookback + 1) : -1]
    if not recent.empty and bool((recent["close"] > recent["bb_upper"]).any()):
        return False

    volume = _value(df, "volume")
    volume20 = _value(df, "vol_ma20", -2)  # 前 20 日均量（不含今日）
    if not (volume20 > 0.0 and volume >= volume20 * cfg.squeeze_vol_mult):
        return False

    open_price = _value(df, "open")
    high = _value(df, "high")
    low = _value(df, "low")
    if not close > open_price:
        return False
    candle_range = high - low
    close_position = (close - low) / candle_range if candle_range > 0 else 0.0
    return close_position >= cfg.squeeze_close_pos


def is_volume_breakout(df: pd.DataFrame, cfg: MarketConfig) -> bool:
    """判斷是否為「爆量突破」：當日漲幅 > 3% 且成交量 > 20 日均量 2 倍。

    門檻由 ``MarketConfig`` 的 ``volume_breakout_move_min``（預設 3%）與
    ``volume_breakout_vol_mult``（預設 2 倍）控制，是「隔日沖候選」的成立條件之一。

    Args:
        df: 已計算指標的 DataFrame（需有 ``change_pct`` 與 ``vol_mult``）。
        cfg: 市場參數。

    Returns:
        符合時為 True。
    """
    change_pct = _value(df, "change_pct")
    vol_mult = _value(df, "vol_mult")
    if pd.isna(change_pct) or pd.isna(vol_mult):
        return False
    return bool(
        change_pct > cfg.volume_breakout_move_min and vol_mult > cfg.volume_breakout_vol_mult
    )


def build_tags(category: str, df: pd.DataFrame, cfg: MarketConfig) -> list[str]:
    """依規則產生候選標籤。

    規則定義：
    - 隔日沖候選：符合「回後買上漲」或「低檔起漲」或布林收斂突破或爆量突破。
    - 當沖候選（做多）：符合「多頭排列」且當日漲幅 > 2% 且量 > 1.5 倍均量且收盤 > 前日高。
    - 當沖候選（做空）：符合「高檔起跌」或「月線壓力」且當日跌幅 > 2% 且量放大且收盤 < 前日低。

    Args:
        category: 此 Signal 所屬分類。
        df: 已計算指標的 DataFrame。
        cfg: 市場參數。

    Returns:
        候選標籤清單（可能為空）。
    """
    tags: list[str] = []
    close = _value(df, "close")
    change_pct = _value(df, "change_pct")
    vol_mult = _value(df, "vol_mult")
    prev_high = _value(df, "high", -2)
    prev_low = _value(df, "low", -2)

    squeeze_breakout = is_bollinger_squeeze_breakout(df, cfg)
    volume_breakout = is_volume_breakout(df, cfg)
    if category in (CATEGORY_PULLBACK_BUY, CATEGORY_BOTTOM_RISE) or squeeze_breakout or volume_breakout:
        tags.append(TAG_NEXT_DAY)

    if (
        category == CATEGORY_BULL_ALIGN
        and change_pct > cfg.tag_move_min
        and vol_mult > cfg.tag_volume_mult
        and close > prev_high
    ):
        tags.append(TAG_DAYTRADE_LONG)

    prev_volume = _value(df, "volume", -2)
    volume_expand = prev_volume > 0.0 and _value(df, "volume") > prev_volume * cfg.tag_volume_expand
    if (
        category in (CATEGORY_HIGH_BREAK_DOWN, CATEGORY_MONTHLY_PRESSURE)
        and change_pct < -cfg.tag_move_min
        and volume_expand
        and close < prev_low
    ):
        tags.append(TAG_DAYTRADE_SHORT)

    return tags


# ---------------------------------------------------------------------------
# 單檔評估與批次選股
# ---------------------------------------------------------------------------


def passes_pipeline_gate(
    category: str,
    result: "pipeline.PipelineResult | None",
    config: MarketConfig,
) -> bool:
    """判斷某分類的訊號是否通過 7 步進場檢核門檻。

    朱家泓 7 步是「進場做多」流程，因此只套用於多方分類；
    空方分類一律通過（維持多空對等，不做不對稱的做空加嚴）。

    Args:
        category: 六大分類之一。
        result: 該檔股票的 7 步檢核結果（計算失敗時為 None）。
        config: 市場參數（``pipeline_gate`` 為 False 時不設門檻）。

    Returns:
        允許輸出此分類訊號時為 True。
    """
    if not config.pipeline_gate:
        return True
    if category not in BULL_CATEGORIES:
        return True
    if result is None:  # 檢核失敗時保守起見不輸出多方訊號
        return False
    return result.decision in PIPELINE_REQUIRED_DECISIONS


def evaluate_signals(
    symbol: str,
    name: str,
    df: pd.DataFrame,
    config: MarketConfig,
) -> list[Signal]:
    """評估單一股票符合的分類，回傳所有符合的 Signal。

    必備條件（不滿足直接回傳空清單）：
    1. K 棒數量足夠計算所有指標。
    2. ADX(14) > 20。
    3. 20 日均成交金額 ≥ 市場流動性門檻。
    4. 股價 > 市場股價下限（台股 10 元、美股 5 美元，``MarketConfig.min_price``）。

    再加一道 7 步進場檢核（``pipeline.py``）：多方分類的訊號必須決策為
    ``GO`` 或 ``等待`` 才輸出（見 :func:`passes_pipeline_gate`）。

    Args:
        symbol: 股票代碼。
        name: 股票名稱。
        df: 已計算指標的 DataFrame。
        config: 市場參數。

    Returns:
        符合的 Signal 清單（最多 6 筆）。
    """
    try:
        if df is None or len(df) < config.min_bars:
            return []

        adx_value = _value(df, "adx")
        if not adx_value > config.adx_threshold:
            return []

        turnover = _value(df, "turnover_ma20")
        if not turnover >= config.min_turnover:
            return []

        close = _value(df, "close")
        change_pct = _value(df, "change_pct")
        vol_mult = _value(df, "vol_mult")
        if pd.isna(close) or pd.isna(change_pct):
            return []
        if not close > config.min_price:
            return []

        pipeline_result: "pipeline.PipelineResult | None" = None
        if config.pipeline_gate:
            try:
                pipeline_result = pipeline.evaluate_pipeline(df, config)
            except Exception as exc:  # 7 步檢核失敗不影響其他分類
                logger.warning("%s 7 步進場檢核失敗：%s", symbol, exc)
                pipeline_result = None

        signals: list[Signal] = []
        for category in CATEGORIES:
            checker = CATEGORY_CHECKERS[category]
            try:
                triggers = checker(df, config)
            except Exception as exc:  # 單一分類失敗不影響其他分類
                logger.warning("%s 分類「%s」計算失敗：%s", symbol, category, exc)
                continue
            if not triggers:
                continue
            if not passes_pipeline_gate(category, pipeline_result, config):
                logger.info(
                    "%s 符合「%s」但 7 步進場檢核為 %s，不輸出",
                    symbol,
                    category,
                    pipeline_result.decision if pipeline_result else "無法計算",
                )
                continue
            try:
                tags = build_tags(category, df, config)
            except Exception as exc:
                logger.warning("%s 候選標籤計算失敗：%s", symbol, exc)
                tags = []
            signal = Signal(
                symbol=symbol,
                name=name,
                market=config.market,
                category=category,
                close=close,
                change_pct=change_pct,
                adx=adx_value,
                vol_mult=vol_mult if not pd.isna(vol_mult) else 0.0,
                triggers=triggers,
                tags=tags,
            )
            if pipeline_result is not None and category in BULL_CATEGORIES:
                signal.pipeline_decision = pipeline_result.decision
                signal.pipeline_score = pipeline_result.score
            signals.append(signal)
        return signals
    except Exception as exc:  # 單檔股票計算失敗不影響其他股票
        logger.warning("%s 計算失敗：%s", symbol, exc)
        return []


def sort_signals(signals: list[Signal]) -> list[Signal]:
    """排序選股結果：先依六大分類順序，再依漲跌幅絕對值由大到小。

    Args:
        signals: 選股結果清單。

    Returns:
        排序後的新清單。
    """
    order = {name: index for index, name in enumerate(CATEGORIES)}
    return sorted(signals, key=lambda item: (order.get(item.category, 99), -abs(item.change_pct)))


def screen_tickers(
    tickers: Iterable[str],
    market: str,
    name_map: dict[str, str] | None = None,
    period: str = "1y",
    use_cache: bool = True,
    resolve_names: bool = True,
) -> list[Signal]:
    """對一批股票執行完整選股流程。

    流程：批次拉取資料 → 計算指標 → 評估六大分類 → 補齊股票名稱 → 排序。
    任何單檔股票的例外都不會中斷整體流程。

    Args:
        tickers: 股票代碼清單。
        market: ``TW`` 或 ``US``。
        name_map: ``{代碼: 名稱}``，查不到名稱時才向 yfinance 查詢。
        period: 拉取期間，預設一年。
        use_cache: 是否使用 fetcher 的快取。
        resolve_names: 是否為未知名稱的股票查詢名稱。

    Returns:
        排序後的 Signal 清單。
    """
    config = get_config(market)
    symbols = [
        symbol
        for symbol in dict.fromkeys(normalize_symbol(ticker, config.market) for ticker in tickers)
        if symbol
    ]
    if not symbols:
        return []

    names: dict[str, str] = {
        normalize_symbol(key, config.market): value for key, value in (name_map or {}).items()
    }
    data = fetcher.fetch_ohlcv(symbols, period=period, use_cache=use_cache)

    signals: list[Signal] = []
    for symbol in symbols:
        frame = data.get(symbol)
        if frame is None or frame.empty:
            logger.warning("無資料，略過：%s", symbol)
            continue
        try:
            enriched = indicators.add_indicators(frame, ma_periods=config.ma_periods)
        except Exception as exc:  # 單檔指標計算失敗不影響其他股票
            logger.warning("%s 指標計算失敗：%s", symbol, exc)
            continue
        signals.extend(evaluate_signals(symbol, names.get(symbol) or symbol, enriched, config))

    if resolve_names:
        unknown = sorted({signal.symbol for signal in signals if signal.name == signal.symbol})
        if unknown:
            try:
                resolved = fetcher.fetch_names(unknown)
            except Exception as exc:
                logger.warning("查詢股票名稱失敗：%s", exc)
                resolved = {}
            for signal in signals:
                if signal.name == signal.symbol and resolved.get(signal.symbol):
                    signal.name = resolved[signal.symbol]

    return sort_signals(signals)


# ---------------------------------------------------------------------------
# 自選股清單（settings.yaml）
# ---------------------------------------------------------------------------

#: 內建自選股清單（settings.yaml 不存在時的備援，格式：{代碼: 名稱}）
DEFAULT_WATCHLIST: dict[str, dict[str, str]] = {
    MARKET_TW: {
        "2330.TW": "台積電",
        "2317.TW": "鴻海",
        "2454.TW": "聯發科",
        "2308.TW": "台達電",
        "2382.TW": "廣達",
        "2357.TW": "華碩",
        "2379.TW": "瑞昱",
        "3711.TW": "日月光投控",
        "3008.TW": "大立光",
        "6669.TW": "緯穎",
        "2881.TW": "富邦金",
        "2882.TW": "國泰金",
        "2884.TW": "玉山金",
        "2886.TW": "兆豐金",
        "2891.TW": "中信金",
        "1301.TW": "台塑",
        "1303.TW": "南亞",
        "6505.TW": "台塑化",
        "2603.TW": "長榮",
        "2609.TW": "陽明",
        "2615.TW": "萬海",
        "2412.TW": "中華電",
        "1216.TW": "統一",
        "2207.TW": "和泰車",
    },
    MARKET_US: {
        "AAPL": "蘋果",
        "MSFT": "微軟",
        "NVDA": "輝達",
        "AMZN": "亞馬遜",
        "GOOGL": "Alphabet",
        "META": "Meta",
        "TSLA": "特斯拉",
        "AVGO": "博通",
        "AMD": "超微",
        "TSM": "台積電ADR",
        "NFLX": "網飛",
        "COST": "好市多",
        "JPM": "摩根大通",
        "V": "Visa",
        "MA": "萬事達卡",
        "UNH": "聯合健康",
        "XOM": "埃克森美孚",
        "JNJ": "嬌生",
        "WMT": "沃爾瑪",
        "PG": "寶僑",
        "HD": "家得寶",
        "ORCL": "甲骨文",
        "CRM": "Salesforce",
        "ADBE": "Adobe",
    },
}


def load_settings(path: str | Path = "settings.yaml") -> dict[str, Any]:
    """讀取設定檔（settings.yaml），任何錯誤都回傳空字典。

    Args:
        path: 設定檔路徑。

    Returns:
        設定內容字典。
    """
    settings_path = Path(path)
    if not settings_path.exists():
        logger.info("找不到設定檔 %s，使用內建自選股清單", settings_path)
        return {}
    try:
        with settings_path.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        logger.warning("讀取設定檔 %s 失敗：%s", settings_path, exc)
        return {}


def save_settings(settings: dict[str, Any], path: str | Path = "settings.yaml") -> bool:
    """寫入設定檔（失敗僅記 log，不中斷程式）。

    Args:
        settings: 設定內容字典。
        path: 設定檔路徑。

    Returns:
        寫入成功為 True。
    """
    settings_path = Path(path)
    try:
        with settings_path.open("w", encoding="utf-8") as handle:
            yaml.safe_dump(settings, handle, allow_unicode=True, sort_keys=False)
        return True
    except Exception as exc:
        logger.warning("寫入設定檔 %s 失敗：%s", settings_path, exc)
        return False


def get_watchlist(settings: dict[str, Any], market: str) -> dict[str, str]:
    """從設定檔取出某一市場的自選股清單。

    支援兩種寫法：``{代碼: 名稱}`` 字典，或 ``[代碼, ...]`` 清單。

    Args:
        settings: 設定字典。
        market: ``TW`` 或 ``US``。

    Returns:
        ``{正規化代碼: 名稱}``；設定檔沒有該市場時回傳內建清單。
    """
    key = str(market).strip().upper()
    container = settings.get("watchlist") if isinstance(settings.get("watchlist"), dict) else {}
    section: Any = None
    for candidate in (key, key.lower(), MARKET_LABELS.get(key, "")):
        if candidate and candidate in container:
            section = container[candidate]
            break

    watchlist: dict[str, str] = {}
    if isinstance(section, dict):
        for symbol, name in section.items():
            normalized = normalize_symbol(symbol, key)
            if normalized:
                watchlist[normalized] = str(name).strip() if name else normalized
    elif isinstance(section, list):
        for symbol in section:
            normalized = normalize_symbol(symbol, key)
            if normalized:
                watchlist.setdefault(normalized, normalized)

    if watchlist:
        return watchlist
    return dict(DEFAULT_WATCHLIST.get(key, {}))


def resolve_watchlist(
    settings: dict[str, Any],
    market: str,
    tickers_override: str = "",
) -> tuple[list[str], dict[str, str]]:
    """決定這次要掃描的清單（命令列 ``--tickers`` 可覆蓋設定檔）。

    Args:
        settings: 設定字典。
        market: ``TW`` 或 ``US``。
        tickers_override: 以逗號分隔的代碼字串，空字串代表使用自選股清單。

    Returns:
        ``(代碼清單, {代碼: 名稱})``。
    """
    key = str(market).strip().upper()
    watchlist = get_watchlist(settings, key)

    override = [normalize_symbol(item, key) for item in str(tickers_override or "").split(",")]
    override = [item for item in dict.fromkeys(override) if item]
    if override:
        return override, {symbol: watchlist.get(symbol, symbol) for symbol in override}

    return list(watchlist.keys()), watchlist


#: 候選池設定預設值（對應 settings.yaml 的 ``universe`` 區塊）
UNIVERSE_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "us_source": universe.US_SOURCE,
    "us_screeners": list(universe.US_SCREENERS),
    "us_screen_count": universe.US_SCREEN_COUNT,
    "tw_markets": list(universe.TW_MARKETS),
    "cache_hours": universe.CACHE_TTL_HOURS,
    "top_n": 20,
}


def get_universe_config(settings: dict[str, Any]) -> dict[str, Any]:
    """取出並正規化設定檔的 ``universe`` 區塊。

    設定檔沒有這個區塊時全部使用 :data:`UNIVERSE_DEFAULTS`（候選池預設開啟）。

    Args:
        settings: 設定字典。

    Returns:
        正規化後的候選池設定字典。
    """
    config: dict[str, Any] = dict(UNIVERSE_DEFAULTS)
    section = settings.get("universe") if isinstance(settings.get("universe"), dict) else {}
    for key, value in section.items():
        if value is not None:
            config[str(key)] = value

    config["enabled"] = bool(config.get("enabled", True))
    source = str(config.get("us_source") or universe.US_SOURCE).strip().lower()
    config["us_source"] = source if source in universe.US_SOURCES else universe.US_SOURCE
    for key in ("us_screen_count", "top_n"):
        try:
            config[key] = int(config.get(key, UNIVERSE_DEFAULTS[key]) or 0)
        except (TypeError, ValueError):
            config[key] = int(UNIVERSE_DEFAULTS[key])
    try:
        config["cache_hours"] = float(config.get("cache_hours", universe.CACHE_TTL_HOURS))
    except (TypeError, ValueError):
        config["cache_hours"] = universe.CACHE_TTL_HOURS
    for key in ("us_screeners", "tw_markets"):
        raw = config.get(key)
        if isinstance(raw, str):
            raw = [item.strip() for item in raw.split(",")]
        items = [str(item).strip() for item in raw or [] if str(item).strip()]
        config[key] = items or list(UNIVERSE_DEFAULTS[key])
    return config


#: 推播設定預設值（對應 settings.yaml 的 ``push`` 區塊）
PUSH_DEFAULTS: dict[str, Any] = {
    "style": notifier.STYLE_COMPACT,
    "per_category": notifier.DEFAULT_PER_CATEGORY,
    "show_empty": False,
    "show_tags": True,
    "show_futures": True,
}


def get_push_config(settings: dict[str, Any]) -> dict[str, Any]:
    """取出並正規化設定檔的 ``push`` 區塊。

    設定檔沒有這個區塊時使用 :data:`PUSH_DEFAULTS`（精簡版、每類 5 筆）。

    Args:
        settings: 設定字典。

    Returns:
        正規化後的推播設定字典，``style`` 只會是 ``compact`` 或 ``full``。
    """
    config: dict[str, Any] = dict(PUSH_DEFAULTS)
    section = settings.get("push") if isinstance(settings.get("push"), dict) else {}
    for key, value in section.items():
        if value is not None:
            config[str(key)] = value

    style = str(config.get("style", PUSH_DEFAULTS["style"])).strip().lower()
    config["style"] = style if style in (notifier.STYLE_COMPACT, notifier.STYLE_FULL) else PUSH_DEFAULTS["style"]
    try:
        config["per_category"] = int(config.get("per_category", PUSH_DEFAULTS["per_category"]) or 0)
    except (TypeError, ValueError):
        config["per_category"] = int(PUSH_DEFAULTS["per_category"])
    config["show_empty"] = bool(config.get("show_empty", False))
    config["show_tags"] = bool(config.get("show_tags", True))
    config["show_futures"] = bool(config.get("show_futures", True))
    return config


def merge_pool(
    market: str,
    tickers: Sequence[str],
    names: dict[str, str],
    pool: dict[str, str],
) -> tuple[list[str], dict[str, str]]:
    """把候選池併入自選股清單（自選股優先、去除重複代碼）。

    Args:
        market: ``TW`` 或 ``US``。
        tickers: 自選股代碼清單（排在最前面）。
        names: 自選股的 ``{代碼: 名稱}``。
        pool: 候選池 ``{代碼: 名稱}``。

    Returns:
        ``(合併後代碼清單, 合併後名稱對照)``。
    """
    key = str(market).strip().upper()
    merged = list(tickers)
    merged_names = dict(names)
    for symbol, name in pool.items():
        normalized = normalize_symbol(symbol, key)
        if not normalized or normalized in merged_names:
            continue
        merged.append(normalized)
        merged_names[normalized] = str(name).strip() or normalized
    return merged, merged_names


def resolve_scan_targets(
    settings: dict[str, Any],
    market: str,
    tickers_override: str = "",
    use_universe: bool = True,
) -> tuple[list[str], dict[str, str]]:
    """決定這次要掃描的完整清單：自選股清單 ＋ 自動候選池。

    自選股永遠排在前面（名稱以自選股為準），候選池只補進自選股沒有的代碼。
    ``--tickers`` 明確指定時不擴充；候選池失敗時自動退回自選股清單。

    Args:
        settings: 設定字典。
        market: ``TW`` 或 ``US``。
        tickers_override: 以逗號分隔的代碼字串（覆蓋自選股清單）。
        use_universe: 是否允許擴充候選池（``--universe off`` 時為 False）。

    Returns:
        ``(代碼清單, {代碼: 名稱})``。
    """
    key = str(market).strip().upper()
    label = MARKET_LABELS.get(key, key)
    tickers, names = resolve_watchlist(settings, key, tickers_override)
    if str(tickers_override or "").strip() or not use_universe:
        return tickers, names

    config = get_universe_config(settings)
    if not config["enabled"]:
        logger.info("%s候選池已在設定檔關閉，只用自選股清單（%d 檔）", label, len(tickers))
        return tickers, names

    try:
        pool = universe.get_universe(key, config)
    except Exception as exc:  # 候選池失敗不影響自選股流程
        logger.warning("取得%s候選池失敗，只用自選股清單：%s", label, exc)
        return tickers, names
    if not pool:
        logger.info("%s候選池為空，只用自選股清單（%d 檔）", label, len(tickers))
        return tickers, names

    merged, merged_names = merge_pool(key, tickers, names, pool)
    added = len(merged) - len(tickers)
    logger.info("%s候選池加入 %d 檔（自選股 %d 檔 → 合計 %d 檔）", label, added, len(tickers), len(merged))
    return merged, merged_names


def mark_stock_futures(
    signals: Sequence[Signal],
    market: str,
    use_cache: bool = True,
) -> int:
    """標記訊號是否有對應的個股期貨（期交所股票期貨標的）。

    只有台股有股票期貨（美股固定不標記）。清單只含代號與簡稱，取得失敗時
    全部維持 ``has_futures=False``，不影響選股流程。

    Args:
        signals: 選股結果清單（就地設定 ``has_futures``）。
        market: ``TW`` 或 ``US``。
        use_cache: 是否使用期交所標的清單快取。

    Returns:
        被標記為有個股期貨的筆數（非台股或清單取得失敗時為 0）。
    """
    if str(market).strip().upper() != MARKET_TW or not signals:
        return 0
    try:
        futures = universe.load_tw_stock_futures(use_cache=use_cache)
    except Exception as exc:  # 外部資料失敗不影響選股
        logger.warning("取得個股期貨標的清單失敗：%s", exc)
        return 0
    if not futures:
        logger.info("個股期貨標的清單為空，略過標記")
        return 0

    marked = 0
    for signal in signals:
        signal.has_futures = signal.symbol in futures
        if signal.has_futures:
            marked += 1
    logger.info("個股期貨標的：%d／%d 檔", marked, len(signals))
    return marked


def limit_signals(signals: Sequence[Signal], top_n: int = 0) -> list[Signal]:
    """限制輸出筆數（避免候選池模式下 Telegram 訊息爆量）。

    Args:
        signals: 已排序的選股結果。
        top_n: 最多保留幾筆；0 或負數代表不限制。

    Returns:
        截取後的新清單。
    """
    if not top_n or int(top_n) <= 0:
        return list(signals)
    return list(signals[: int(top_n)])


# ---------------------------------------------------------------------------
# 命令列入口（GitHub Actions 每日定時任務）
# ---------------------------------------------------------------------------


def setup_logging(level: int = logging.INFO) -> None:
    """設定命令列 log 格式。

    Args:
        level: log 等級。
    """
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s：%(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
        force=True,
    )


def run_market(
    market: str,
    settings: dict[str, Any],
    tickers_override: str = "",
    period: str = "1y",
    use_cache: bool = True,
    push: bool = True,
    use_universe: bool = True,
    top_n: int = 0,
) -> list[Signal]:
    """執行單一市場的完整流程（選股 → 推播 → 印出訊息）。

    任何錯誤都只記 log 不中斷其他市場。

    Args:
        market: ``TW`` 或 ``US``。
        settings: 設定字典。
        tickers_override: 以逗號分隔的代碼字串（覆蓋自選股清單）。
        period: yfinance 拉取期間。
        use_cache: 是否使用快取。
        push: 是否推播 Telegram。
        use_universe: 是否允許自動候選池擴充掃描範圍。
        top_n: 最多輸出幾筆（0 代表讀取設定檔；負數代表不限制）。
            完整版（``push.style: full``）讀 ``universe.top_n``；精簡版（``compact``）則代表
            每個分類最多幾筆（讀 ``push.per_category``）。

    Returns:
        該市場的 Signal 清單（完整清單，不受 ``top_n`` 影響）。
    """
    config = get_config(market)
    label = MARKET_LABELS.get(config.market, config.market)
    tickers, names = resolve_scan_targets(settings, config.market, tickers_override, use_universe)
    if not tickers:
        logger.warning("%s自選股清單為空，略過", label)
        return []

    logger.info("%s開始選股，共 %d 檔", label, len(tickers))
    try:
        signals = screen_tickers(
            tickers,
            config.market,
            name_map=names,
            period=period,
            use_cache=use_cache,
        )
    except Exception as exc:  # 整體流程保護，單檔例外已在 screen_tickers 內處理
        logger.error("%s選股失敗：%s", label, exc)
        return []

    logger.info("%s選股完成：%d 筆訊號", label, len(signals))
    mark_stock_futures(signals, config.market)

    push_config = get_push_config(settings)
    style = str(push_config["style"])
    show_empty = bool(push_config.get("show_empty", False))
    show_tags = bool(push_config.get("show_tags", True))
    show_futures = bool(push_config.get("show_futures", True))
    if style == notifier.STYLE_COMPACT:
        # 精簡版由 notifier 依分類各自排序與截取，因此傳完整清單；--top 正數視為每類上限
        if int(top_n or 0) > 0:
            per_category = int(top_n)
        elif int(top_n or 0) < 0:
            per_category = 0  # 負數代表不限制
        else:
            per_category = int(push_config.get("per_category", notifier.DEFAULT_PER_CATEGORY))
        payload = signals
        logger.info("%s精簡版輸出：每類最多 %d 筆（共 %d 筆符合）", label, per_category, len(signals))
    else:
        if int(top_n or 0) > 0:
            limit = int(top_n)
        elif int(top_n or 0) < 0:
            limit = 0  # 負數代表不限制
        else:
            limit = int(get_universe_config(settings).get("top_n", 0))
        per_category = 0
        payload = limit_signals(signals, limit)
        if len(payload) < len(signals):
            logger.info("%s輸出上限 %d 筆（共 %d 筆）", label, len(payload), len(signals))

    if push:
        try:
            notifier.push_signals(
                payload,
                config.market,
                total=len(signals),
                style=style,
                per_category=per_category,
                show_empty=show_empty,
                show_tags=show_tags,
                show_futures=show_futures,
            )
        except Exception as exc:  # 推播失敗不中斷主程式
            logger.error("%s Telegram 推播失敗：%s", label, exc)

    try:
        print(
            notifier.format_signals(
                payload,
                config.market,
                total=len(signals),
                style=style,
                per_category=per_category,
                show_empty=show_empty,
                show_tags=show_tags,
                show_futures=show_futures,
            )
        )
    except Exception as exc:
        logger.warning("%s 輸出訊息失敗：%s", label, exc)

    return signals


def main(argv: Sequence[str] | None = None) -> int:
    """命令列主程式。

    Args:
        argv: 參數清單，None 代表讀取 ``sys.argv``。

    Returns:
        程序結束碼（0 代表完成，1 代表完全沒有任何市場成功執行）。
    """
    parser = argparse.ArgumentParser(
        prog="screener.py",
        description="TW stock / US stock screener（純 Boolean 條件，朱家泓邏輯），支援 Telegram 推播",
    )
    parser.add_argument(
        "--market",
        choices=["tw", "us", "both"],
        default="both",
        help="要掃描的市場：tw／us／both（預設 both）",
    )
    parser.add_argument("--tickers", default="", help="以逗號分隔的代碼，覆蓋 settings.yaml 的自選股")
    parser.add_argument("--settings", default="settings.yaml", help="設定檔路徑（預設 settings.yaml）")
    parser.add_argument("--period", default="1y", help="yfinance 拉取期間（預設 1y）")
    parser.add_argument("--no-push", action="store_true", help="只印出結果，不推播 Telegram")
    parser.add_argument("--no-cache", action="store_true", help="忽略本機快取，重新向 yfinance 拉取")
    parser.add_argument("--quiet", action="store_true", help="只顯示警告以上的 log")
    parser.add_argument(
        "--universe",
        choices=["auto", "off"],
        default="auto",
        help="候選池：auto=依 settings.yaml 的 universe 設定（預設開啟）；off=只掃自選股清單",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=0,
        help="最多輸出幾筆（0=讀 settings.yaml 的 universe.top_n，負數=不限制）",
    )
    args = parser.parse_args(argv)

    setup_logging(logging.WARNING if args.quiet else logging.INFO)
    notifier.load_dotenv()

    settings = load_settings(args.settings)
    markets = [MARKET_TW, MARKET_US] if args.market == "both" else [args.market.upper()]
    use_universe = args.universe != "off"
    top_n = -1 if args.top < 0 else args.top

    executed = 0
    for market in markets:
        try:
            run_market(
                market,
                settings,
                tickers_override=args.tickers,
                period=args.period,
                use_cache=not args.no_cache,
                push=not args.no_push,
                use_universe=use_universe,
                top_n=top_n,
            )
            executed += 1
        except Exception as exc:  # 單一市場失敗不影響另一個市場
            logger.error("%s 執行失敗：%s", market, exc)

    return 0 if executed else 1


if __name__ == "__main__":
    raise SystemExit(main())
