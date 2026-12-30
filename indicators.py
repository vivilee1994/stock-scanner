"""技術指標計算模組：SMA、ADX、布林通道、量能與斜率。

本模組為純函式計算，不涉及任何網路存取與選股判斷（判斷邏輯在 screener.py）。
所有函式輸入皆為 fetcher.normalize_ohlcv 產生的 DataFrame，欄位為小寫：
open / high / low / close / volume，索引為日期（DatetimeIndex）。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# 預設參數
# ---------------------------------------------------------------------------

#: 台股預設均線週期（美股為 20/50/200，由 screener.MarketConfig 傳入）
DEFAULT_MA_PERIODS: tuple[int, ...] = (5, 10, 20, 60)
#: ADX 週期（規則要求 ADX(14) > 20）
ADX_PERIOD: int = 14
#: 斜率計算窗口（5 個交易日）
SLOPE_WINDOW: int = 5
#: 布林通道參數
BB_PERIOD: int = 20
BB_STD: float = 2.0
#: 量能均線週期（規則：20 日均量）
VOLUME_MA_PERIOD: int = 20
#: 短均量週期（7 步檢核的「攻擊量」：> 5 日均量 × 1.2）
VOLUME_MA_SHORT: int = 5
#: 成交金額均線週期（流動性門檻用 20 日均成交金額）
TURNOVER_MA_PERIOD: int = 20
#: KD 參數（朱家泓講義實戰參數 5, 3, 3）
KD_PERIOD: int = 5
KD_K_SMOOTH: int = 3
KD_D_SMOOTH: int = 3
#: MACD 參數（朱家泓講義實戰參數 10, 20, 10）
MACD_FAST: int = 10
MACD_SLOW: int = 20
MACD_SIGNAL: int = 10
#: 短線轉折波採用的均線週期（突破 5 均取底、跌破 5 均取頭）
SWING_MA_PERIOD: int = 5


# ---------------------------------------------------------------------------
# 基礎指標
# ---------------------------------------------------------------------------


def sma(series: pd.Series, period: int) -> pd.Series:
    """計算簡單移動平均（SMA）。

    Args:
        series: 價格或成交量序列。
        period: 均線週期。

    Returns:
        週期不足時為 NaN 的移動平均序列。
    """
    return series.rolling(window=period, min_periods=period).mean()


def slope_percent(series: pd.Series, window: int = SLOPE_WINDOW) -> pd.Series:
    """計算序列的平均斜率，單位為「百分比／日」。

    斜率定義：``(series[t] - series[t-window]) / series[t-window] * 100 / window``。
    正值代表均線上揚、負值代表均線下彎，數值大小可直接比較不同價格的商品。

    Args:
        series: 任一序列（通常為均線）。
        window: 斜率計算窗口（交易日數）。

    Returns:
        與輸入同索引的斜率序列（前 window 筆為 NaN）。
    """
    base = series.shift(window)
    slope = (series - base) / base.replace(0.0, np.nan) * 100.0
    return slope / float(window)


def true_range(df: pd.DataFrame) -> pd.Series:
    """計算真實區間（True Range）。

    Args:
        df: 含 high / low / close 欄位的 OHLCV DataFrame。

    Returns:
        真實區間序列。
    """
    prev_close = df["close"].shift(1)
    ranges = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    )
    return ranges.max(axis=1)


def adx(df: pd.DataFrame, period: int = ADX_PERIOD) -> pd.Series:
    """計算 ADX（平均趨向指標），採用 Wilder 平滑法。

    Args:
        df: 含 high / low / close 欄位的 OHLCV DataFrame。
        period: ADX 週期，預設 14。

    Returns:
        ADX 序列（前段為 NaN）。
    """
    alpha = 1.0 / float(period)
    up_move = df["high"].diff()
    down_move = -df["low"].diff()

    plus_dm = np.where((up_move > down_move) & (up_move > 0.0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0.0), down_move, 0.0)

    tr = true_range(df)
    atr = tr.ewm(alpha=alpha, adjust=False, min_periods=period).mean()

    plus_di = (
        100.0
        * pd.Series(plus_dm, index=df.index)
        .ewm(alpha=alpha, adjust=False, min_periods=period)
        .mean()
        / atr.replace(0.0, np.nan)
    )
    minus_di = (
        100.0
        * pd.Series(minus_dm, index=df.index)
        .ewm(alpha=alpha, adjust=False, min_periods=period)
        .mean()
        / atr.replace(0.0, np.nan)
    )

    di_sum = (plus_di + minus_di).replace(0.0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / di_sum
    return dx.ewm(alpha=alpha, adjust=False, min_periods=period).mean()


def bollinger(
    close: pd.Series,
    period: int = BB_PERIOD,
    num_std: float = BB_STD,
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """計算布林通道。

    Args:
        close: 收盤價序列。
        period: 通道週期，預設 20。
        num_std: 標準差倍數，預設 2。

    Returns:
        ``(上軌, 中軌, 下軌)`` 三條序列。
    """
    mid = sma(close, period)
    std = close.rolling(window=period, min_periods=period).std(ddof=0)
    upper = mid + num_std * std
    lower = mid - num_std * std
    return upper, mid, lower


def volume_multiple(volume: pd.Series, period: int = VOLUME_MA_PERIOD) -> pd.Series:
    """計算成交量倍數（今日量 / N 日均量）。

    Args:
        volume: 成交量序列。
        period: 均量週期，預設 20。

    Returns:
        量能倍數序列（均量為 0 時為 NaN）。
    """
    avg = sma(volume, period)
    return volume / avg.replace(0.0, np.nan)


def kd(
    df: pd.DataFrame,
    period: int = KD_PERIOD,
    k_smooth: int = KD_K_SMOOTH,
    d_smooth: int = KD_D_SMOOTH,
) -> tuple[pd.Series, pd.Series]:
    """計算 KD 指標（預設 5, 3, 3）。

    公式：``RSV = (收盤 - 近 N 日最低) / (近 N 日最高 - 近 N 日最低) * 100``，
    ``K = 2/3 * 前一日 K + 1/3 * RSV``、``D = 2/3 * 前一日 D + 1/3 * K``。

    Args:
        df: 含 high / low / close 欄位的 OHLCV DataFrame。
        period: RSV 回看期數，預設 5。
        k_smooth: K 值平滑期數，預設 3（即 1/3 權重）。
        d_smooth: D 值平滑期數，預設 3（即 1/3 權重）。

    Returns:
        ``(K 序列, D 序列)``，資料不足處為 NaN。
    """
    low_n = df["low"].rolling(window=period, min_periods=period).min()
    high_n = df["high"].rolling(window=period, min_periods=period).max()
    span = (high_n - low_n).replace(0.0, np.nan)
    rsv = (df["close"] - low_n) / span * 100.0
    k = rsv.ewm(alpha=1.0 / float(k_smooth), adjust=False).mean()
    d = k.ewm(alpha=1.0 / float(d_smooth), adjust=False).mean()
    return k, d


def macd(
    close: pd.Series,
    fast: int = MACD_FAST,
    slow: int = MACD_SLOW,
    signal: int = MACD_SIGNAL,
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """計算 MACD 指標（預設 10, 20, 10）。

    Args:
        close: 收盤價序列。
        fast: 快線 EMA 期數，預設 10。
        slow: 慢線 EMA 期數，預設 20。
        signal: 訊號線 EMA 期數，預設 10。

    Returns:
        ``(DIF, DEA, 柱狀體)`` 三條序列，柱狀體為 ``DIF - DEA``。
    """
    ema_fast = close.ewm(span=fast, adjust=False).mean()
    ema_slow = close.ewm(span=slow, adjust=False).mean()
    dif = ema_fast - ema_slow
    dea = dif.ewm(span=signal, adjust=False).mean()
    hist = dif - dea
    return dif, dea, hist


def swing_points(df: pd.DataFrame, ma_period: int = SWING_MA_PERIOD) -> list[dict[str, object]]:
    """依「5 日均線轉折波」找出歷史轉折頭／底（含影線）。

    取點原則（朱家泓初階 CH2）：**突破 5 均取低點為「底」、跌破 5 均取高點為「頭」**。
    作法：收盤價由下往上穿越 5 日均線時，把前一段下跌段的最高價視為「頭」；
    由上往下穿越 5 日均線時，把前一段上漲段的最低價視為「底」。

    Args:
        df: 含 high / low / close 欄位的 OHLCV DataFrame。
        ma_period: 轉折波依據的均線週期，預設 5。

    Returns:
        依時間排序的轉折點清單，每筆為
        ``{"type": "high"|"low", "position": int, "date": index 值, "price": float}``。
    """
    result: list[dict[str, object]] = []
    if df.empty or "close" not in df.columns:
        return result

    ma = sma(df["close"], ma_period)
    highs = df["high"].to_numpy(dtype="float64")
    lows = df["low"].to_numpy(dtype="float64")
    closes = df["close"].to_numpy(dtype="float64")
    ma_values = ma.to_numpy(dtype="float64")
    dates = list(df.index)

    state: str | None = None
    leg_start = 0
    for position in range(len(df)):
        ma_value = ma_values[position]
        if np.isnan(ma_value):
            continue
        if state is None:
            state = "up" if closes[position] >= ma_value else "down"
            leg_start = position
            continue
        if state == "up" and closes[position] < ma_value:
            window = highs[leg_start : position + 1]
            offset = int(np.argmax(window))
            peak = leg_start + offset
            result.append(
                {
                    "type": "high",
                    "position": peak,
                    "date": dates[peak],
                    "price": float(highs[peak]),
                }
            )
            state = "down"
            leg_start = peak
        elif state == "down" and closes[position] > ma_value:
            window = lows[leg_start : position + 1]
            offset = int(np.argmin(window))
            trough = leg_start + offset
            result.append(
                {
                    "type": "low",
                    "position": trough,
                    "date": dates[trough],
                    "price": float(lows[trough]),
                }
            )
            state = "up"
            leg_start = trough
    return result


# ---------------------------------------------------------------------------
# 一次補齊所有欄位
# ---------------------------------------------------------------------------


def add_indicators(
    df: pd.DataFrame,
    ma_periods: tuple[int, ...] = DEFAULT_MA_PERIODS,
    adx_period: int = ADX_PERIOD,
    slope_window: int = SLOPE_WINDOW,
    bb_period: int = BB_PERIOD,
    bb_std: float = BB_STD,
) -> pd.DataFrame:
    """在 OHLCV DataFrame 上一次補齊選股與繪圖所需的全部指標欄位。

    新增欄位：
        - ``ma{p}``：各週期簡單移動平均（依 ma_periods）
        - ``slope_ma{p}``：各週期均線斜率（%/日）
        - ``adx``：ADX(adx_period)
        - ``bb_upper`` / ``bb_mid`` / ``bb_lower``：布林通道
        - ``bb_width``：布林寬度 ``(上軌-下軌)/中軌*100``（%）
        - ``kd_k`` / ``kd_d``：KD(5,3,3)（7 步檢核用）
        - ``macd_dif`` / ``macd_dea`` / ``macd_hist``：MACD(10,20,10)（7 步檢核用）
        - ``vol_ma20``：20 日均量
        - ``vol_ma5``：5 日均量（7 步檢核「攻擊量」用）
        - ``vol_mult``：量能倍數（今日量 / 20 日均量）
        - ``turnover``：成交金額（收盤價 × 成交量）
        - ``turnover_ma20``：20 日均成交金額（流動性門檻）
        - ``change_pct``：當日漲跌幅（%）

    Args:
        df: 小寫欄位的 OHLCV DataFrame。
        ma_periods: 要計算的均線週期，台股 (5, 10, 20, 60)、美股 (20, 50, 200)。
        adx_period: ADX 週期。
        slope_window: 斜率窗口。
        bb_period: 布林通道週期。
        bb_std: 布林通道標準差倍數。

    Returns:
        帶有上述指標欄位的新 DataFrame（不修改輸入）。
    """
    out = df.copy()

    for period in ma_periods:
        out[f"ma{period}"] = sma(out["close"], period)
        out[f"slope_ma{period}"] = slope_percent(out[f"ma{period}"], slope_window)

    out["adx"] = adx(out, adx_period)

    k_value, d_value = kd(out)
    out["kd_k"] = k_value
    out["kd_d"] = d_value
    dif, dea, hist = macd(out["close"])
    out["macd_dif"] = dif
    out["macd_dea"] = dea
    out["macd_hist"] = hist

    upper, mid, lower = bollinger(out["close"], bb_period, bb_std)
    out["bb_upper"] = upper
    out["bb_mid"] = mid
    out["bb_lower"] = lower
    out["bb_width"] = (upper - lower) / mid.replace(0.0, np.nan) * 100.0

    out["vol_ma20"] = sma(out["volume"], VOLUME_MA_PERIOD)
    out["vol_ma5"] = sma(out["volume"], VOLUME_MA_SHORT)
    out["vol_mult"] = volume_multiple(out["volume"], VOLUME_MA_PERIOD)
    out["turnover"] = out["close"] * out["volume"]
    out["turnover_ma20"] = sma(out["turnover"], TURNOVER_MA_PERIOD)
    out["change_pct"] = out["close"].pct_change() * 100.0

    return out
