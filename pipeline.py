"""朱家泓 7 步進場檢核（pipeline）。

把參考專案 ``jason850802/Taiwan-and-USA-Stock-AI-Analyst-V4`` 的 7 步進場 pipeline
機械化為可重複執行的**純 Boolean（數值）**檢核，全程**不使用任何 AI 判斷**，
也**不使用布林通道**（朱家泓的主軸是均線、K 線與量能），只讀取
``indicators.add_indicators`` 已算好的欄位、5 日均線轉折波與 confirmed pivot：

1. 趨勢研判：頭頭高＋底底高＝多頭、頭頭低＋底底低＝空頭、其餘盤整
   （使用 ``indicators.pivot_points`` 的 confirmed pivot，不用未確認的轉折）。
2. 當下位置：回檔 1/2 法則、是否破前低、連漲日數、距近 60 日低點漲幅
   ≤ ``MarketConfig.max_rise_from_low``（台股 45%、美股 50%）。
3. K 線轉折：關鍵進場 K 線「價漲 > 2%、攻擊量、線實、突破 MA5 且過前日高」。
4. 均線架構：均線多頭排列、斜率為正、收盤站上支撐均線、扣低抵高。
5. 量價關係：攻擊量（> 昨量 1.3 倍 **或** > 5 日均量 1.2 倍）、價漲量增、避開高檔爆量收跌。
6. 指標：KD(5,3,3) 三擇一、MACD(10,20,10) 柱狀體走強、RSI(14) < 70 未過熱
   （ADX > 20 已是必備條件，不再重複當步驟，改成有過濾力的 RSI 過熱濾網）。
7. 決策彙總：輸出 ``GO``／``等待``／``NO-GO``、評分與停損雙軌
   （進場價 −5%、收盤跌破關鍵均線）。

本模組是**多方訊號的正式門檻**：``screener.py`` 的 :func:`passes_pipeline_gate` 要求
多方分類的 7 步決策為 ``GO`` 或 ``等待`` 才輸出（空方不套用，因為本流程是進場做多流程），
Telegram 推播與 Streamlit 明細都會顯示決策與評分。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Sequence

import pandas as pd

import indicators

if TYPE_CHECKING:  # 僅型別檢查時匯入，避免循環匯入
    from screener import MarketConfig

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 檢核門檻（與 .clinerules 的「實作備註」同步）
# ---------------------------------------------------------------------------

#: 攻擊量：今量 > 昨量 × 1.3
ATTACK_VOLUME_PREV_MULT: float = 1.3
#: 攻擊量：今量 > 5 日均量 × 1.2
ATTACK_VOLUME_MA5_MULT: float = 1.2
#: 連漲達 N 日視為追高（做多戒律 2）
UP_STREAK_WARN_DAYS: int = 3
#: 回檔 1/2 法則：回檔幅度 < 前波漲幅 1/2 視為弱勢回檔
WEAK_RETRACE_RATIO: float = 0.5
#: 距低點漲幅的回看日數（距近 60 日低點漲幅門檻見 ``MarketConfig.max_rise_from_low``）
LOW_LOOKBACK_DAYS: int = 60
#: 固定停損比例（進場價 −5%）
STOP_LOSS_PCT: float = 0.05
#: 爆大量門檻（基本量 2 倍以上）
BLOW_OFF_VOLUME_MULT: float = 2.0

#: 步驟狀態符號
STATUS_PASS: str = "✅"
STATUS_WARN: str = "⚠️"
STATUS_FAIL: str = "❌"
STATUS_SKIP: str = "➖"

#: 決策文字
DECISION_GO: str = "GO"
DECISION_WAIT: str = "等待"
DECISION_NO_GO: str = "NO-GO"

#: 七個步驟名稱（順序固定）
STEP_NAMES: tuple[str, ...] = (
    "趨勢研判",
    "當下位置",
    "K線轉折",
    "均線架構",
    "量價關係",
    "指標",
    "決策彙總",
)


# ---------------------------------------------------------------------------
# 資料結構
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StepResult:
    """單一步驟的檢核結果。

    Attributes:
        index: 步驟編號（1～7）。
        name: 步驟名稱。
        status: 狀態符號（✅／⚠️／❌／➖）。
        detail: 一行摘要文字。
        checks: 逐項檢核清單，元素為 ``(條件文字, 是否成立)``。
    """

    index: int
    name: str
    status: str
    detail: str
    checks: tuple[tuple[str, bool], ...] = ()


@dataclass(frozen=True)
class PipelineResult:
    """7 步進場檢核的完整結果。

    Attributes:
        steps: 七個步驟的結果（含步驟 7 決策彙總）。
        decision: ``GO``／``等待``／``NO-GO``。
        score: 逐項檢核通過率（0～100）。
        stop_loss_fixed: 固定停損價（收盤價 × 0.95）。
        stop_loss_ma: 關鍵均線停損價（收盤跌破即出場）。
        key_ma: 關鍵均線週期（台股 MA20、美股 MA50）。
        notes: 補充說明（例如戒律提醒）。
    """

    steps: tuple[StepResult, ...]
    decision: str
    score: int
    stop_loss_fixed: float
    stop_loss_ma: float
    key_ma: int
    notes: tuple[str, ...] = ()

    def as_rows(self) -> list[dict[str, str]]:
        """轉成 Streamlit 表格用的列。

        Returns:
            每列含 ``步驟``／``狀態``／``內容``／``通過`` 四個欄位。
        """
        rows: list[dict[str, str]] = []
        for step in self.steps:
            total = len(step.checks)
            passed = sum(1 for _, ok in step.checks if ok)
            rows.append(
                {
                    "步驟": f"{step.index}. {step.name}",
                    "狀態": step.status,
                    "內容": step.detail,
                    "通過": f"{passed}/{total}" if total else "－",
                }
            )
        return rows


def _value(df: pd.DataFrame, column: str, offset: int = -1) -> float:
    """安全取出 DataFrame 某一欄位的數值。

    Args:
        df: 已計算指標的 DataFrame。
        column: 欄位名稱。
        offset: ``iloc`` 位移，預設 -1（最新一根 K 棒）。

    Returns:
        浮點數值；欄位不存在或值為 NaN 時回傳 nan。
    """
    if column not in df.columns or len(df) < abs(offset):
        return float("nan")
    try:
        return float(df[column].iloc[offset])
    except (TypeError, ValueError):
        return float("nan")


# ---------------------------------------------------------------------------
# 各步驟檢核
# ---------------------------------------------------------------------------


def _step_trend(pivots: Sequence[dict[str, object]]) -> StepResult:
    """步驟 1：趨勢研判（頭頭高＋底底高＝多頭）。

    只採用 ``indicators.pivot_points`` 的 **confirmed pivot**（右側已確認），
    未確認的最近轉折不列入比較。

    Args:
        pivots: ``indicators.pivot_points`` 的已確認轉折點清單。

    Returns:
        步驟 1 的檢核結果。
    """
    confirmed = [item for item in pivots if bool(item.get("confirmed", False))]
    highs = [item for item in confirmed if item["type"] == "high"]
    lows = [item for item in confirmed if item["type"] == "low"]
    if len(highs) < 2 or len(lows) < 2:
        return StepResult(
            index=1,
            name=STEP_NAMES[0],
            status=STATUS_SKIP,
            detail="已確認的 pivot 轉折點不足（需至少 2 個頭與 2 個底）",
        )

    last_high, prev_high = float(highs[-1]["price"]), float(highs[-2]["price"])
    last_low, prev_low = float(lows[-1]["price"]), float(lows[-2]["price"])
    higher_high = last_high > prev_high
    higher_low = last_low > prev_low
    checks = (("頭頭高", higher_high), ("底底高", higher_low))

    if higher_high and higher_low:
        status, trend = STATUS_PASS, "多頭"
    elif not higher_high and not higher_low:
        status, trend = STATUS_FAIL, "空頭"
    else:
        status, trend = STATUS_WARN, "盤整"

    detail = (
        f"{trend}：頭 {prev_high:.2f} → {last_high:.2f}、"
        f"底 {prev_low:.2f} → {last_low:.2f}"
        f"（pivot 左 {indicators.PIVOT_LEFT} 右 {indicators.PIVOT_RIGHT}，已確認）"
    )
    return StepResult(index=1, name=STEP_NAMES[0], status=status, detail=detail, checks=checks)


def _up_streak(df: pd.DataFrame) -> int:
    """計算最近連續收漲的交易日數。

    Args:
        df: 已計算指標的 DataFrame（需有 ``change_pct``）。

    Returns:
        連續上漲天數。
    """
    streak = 0
    for value in reversed(df["change_pct"].tolist()):
        try:
            number = float(value)
        except (TypeError, ValueError):
            break
        if number != number or number <= 0.0:  # NaN 或非上漲
            break
        streak += 1
    return streak


def _step_position(df: pd.DataFrame, swings: Sequence[dict[str, object]], config: "MarketConfig") -> StepResult:
    """步驟 2：當下位置（回檔 1/2 法則、破前低、連漲、距低點漲幅）。

    距近 60 日低點漲幅上限由 ``MarketConfig.max_rise_from_low`` 控制
    （台股 45%、美股 50%），超過即視為已追高。

    Args:
        df: 已計算指標的 DataFrame。
        swings: ``indicators.swing_points`` 的轉折點清單（回檔 1/2 法則用）。
        config: 市場參數（讀取 ``max_rise_from_low``）。

    Returns:
        步驟 2 的檢核結果。
    """
    close = _value(df, "close")
    lookback = max(1, min(LOW_LOOKBACK_DAYS, len(df)))
    low_n = float(df["low"].iloc[-lookback:].min())
    rise_pct = (close - low_n) / low_n * 100.0 if low_n > 0 else float("nan")
    rise_limit_pct = config.max_rise_from_low * 100.0
    rise_ok = rise_pct == rise_pct and rise_pct <= rise_limit_pct
    up_streak = _up_streak(df)

    highs = [item for item in swings if item["type"] == "high"]
    lows = [item for item in swings if item["type"] == "low"]
    ratio = float("nan")
    broke_prev_low = False
    if highs and lows:
        peak = highs[-1]
        peak_position = int(peak["position"])
        base_candidates = [item for item in lows if int(item["position"]) < peak_position]
        base = base_candidates[-1] if base_candidates else lows[-1]
        pullback_low = float(df["low"].iloc[peak_position:].min())
        base_low = float(base["price"])
        peak_price = float(peak["price"])
        if peak_price > base_low:
            ratio = (peak_price - pullback_low) / (peak_price - base_low)
        broke_prev_low = pullback_low < base_low

    has_ratio = ratio == ratio  # 非 NaN
    checks = (
        (
            f"回檔幅度未達前波漲幅 1/2（實際 {ratio:.0%}）" if has_ratio else "回檔幅度未達前波漲幅 1/2",
            has_ratio and ratio < WEAK_RETRACE_RATIO,
        ),
        ("回檔未跌破前波起漲低點", not broke_prev_low),
        (f"連漲 {up_streak} 日未達 {UP_STREAK_WARN_DAYS} 日（未追高）", up_streak < UP_STREAK_WARN_DAYS),
        (
            f"距近 {lookback} 日低點漲幅 {rise_pct:.0f}% ≤ {rise_limit_pct:.0f}%（未追高）"
            if rise_pct == rise_pct
            else f"距近 {lookback} 日低點漲幅 ≤ {rise_limit_pct:.0f}%",
            rise_ok,
        ),
    )

    if broke_prev_low:
        status = STATUS_FAIL
        detail = "已跌破前波起漲低點，趨勢遭破壞（逃命波，不可做多）"
    elif has_ratio and ratio < WEAK_RETRACE_RATIO:
        status = STATUS_PASS
        detail = f"弱勢回檔（回檔比 {ratio:.0%} < 50%），回後買上漲正宗場景"
    else:
        status = STATUS_WARN
        detail = "強勢回檔或無回檔資料，需等站回關鍵均線再評估"
    if status == STATUS_PASS and (up_streak >= UP_STREAK_WARN_DAYS or not rise_ok):
        status = STATUS_WARN
        detail = (
            f"{detail}；但已追高或位處高檔（連漲 {up_streak} 日、"
            f"距低點 {rise_pct:.0f}% > 上限 {rise_limit_pct:.0f}%）"
        )

    return StepResult(index=2, name=STEP_NAMES[1], status=status, detail=detail, checks=checks)


def _is_attack_volume(df: pd.DataFrame) -> bool:
    """判斷今日是否為「攻擊量」（> 昨量 1.3 倍 或 > 5 日均量 1.2 倍）。

    Args:
        df: 已計算指標的 DataFrame。

    Returns:
        成立時為 True。
    """
    volume = _value(df, "volume")
    prev_volume = _value(df, "volume", -2)
    vol_ma5 = _value(df, "vol_ma5")
    by_prev = prev_volume > 0.0 and volume > prev_volume * ATTACK_VOLUME_PREV_MULT
    by_ma5 = vol_ma5 > 0.0 and volume > vol_ma5 * ATTACK_VOLUME_MA5_MULT
    return bool(by_prev or by_ma5)


def _step_kline(df: pd.DataFrame, config: "MarketConfig") -> StepResult:
    """步驟 3：K 線轉折（關鍵進場 K 線「價漲、量增、線實、突破」）。

    Args:
        df: 已計算指標的 DataFrame。
        config: 市場參數（使用 ``move_min`` 作為價漲門檻）。

    Returns:
        步驟 3 的檢核結果。
    """
    close = _value(df, "close")
    open_price = _value(df, "open")
    high = _value(df, "high")
    change_pct = _value(df, "change_pct")
    prev_close = _value(df, "close", -2)
    prev_high = _value(df, "high", -2)
    ma5 = _value(df, f"ma{indicators.SWING_MA_PERIOD}")
    if ma5 != ma5:  # 美股均線體系（20/50/200）沒有 ma5 欄位時自行計算
        ma5 = float(indicators.sma(df["close"], indicators.SWING_MA_PERIOD).iloc[-1])

    move_ok = change_pct > config.move_min
    attack_volume = _is_attack_volume(df)
    body = abs(close - open_price)
    upper_shadow = high - max(open_price, close)
    solid_red = close > open_price and body > 0.0 and upper_shadow <= body
    breakout = close > ma5 and close > prev_high
    price_up_black = close > prev_close and close < open_price

    checks = (
        (f"價漲 > {config.move_min:.1f}%（實際 {change_pct:+.2f}%）", move_ok),
        (
            f"攻擊量（> 昨量 {ATTACK_VOLUME_PREV_MULT} 倍 或 > 5 日均量 {ATTACK_VOLUME_MA5_MULT} 倍）",
            attack_volume,
        ),
        ("線實（中長紅實體、上影線不長於實體）", solid_red),
        ("收盤突破 MA5 且突破前一日最高價", breakout),
    )
    passed = sum(1 for _, ok in checks if ok)
    if passed == len(checks):
        status, detail = STATUS_PASS, "出現多頭關鍵進場 K 線（價漲、量增、線實、突破）"
    elif passed >= 3:
        status, detail = STATUS_WARN, f"關鍵 K 線條件不足（{passed}/{len(checks)} 項成立）"
    else:
        status, detail = STATUS_FAIL, f"非關鍵進場 K 線（僅 {passed}/{len(checks)} 項成立）"
    if price_up_black:
        if status == STATUS_PASS:
            status = STATUS_WARN
        detail = f"{detail}；價漲的黑 K（開高走低，戒律 9 不可進場）"

    return StepResult(index=3, name=STEP_NAMES[2], status=status, detail=detail, checks=checks)


def _step_ma(df: pd.DataFrame, config: "MarketConfig") -> StepResult:
    """步驟 4：均線架構（多頭排列、斜率、站上支撐均線、扣低抵高）。

    Args:
        df: 已計算指標的 DataFrame。
        config: 市場參數（使用 ``align_mas``、``slope_mas``、``support_ma``）。

    Returns:
        步驟 4 的檢核結果。
    """
    fast, mid, slow = config.align_mas
    support = config.support_ma
    close = _value(df, "close")
    ma_fast, ma_mid, ma_slow = _value(df, f"ma{fast}"), _value(df, f"ma{mid}"), _value(df, f"ma{slow}")
    support_value = _value(df, f"ma{support}")
    aligned = ma_fast > ma_mid > ma_slow
    slope_ok = all(_value(df, f"slope_ma{period}") > 0.0 for period in config.slope_mas)
    above_support = close > support_value
    deduct_price = _value(df, "close", -(support + 1))
    deduct_ok = close > deduct_price

    checks = (
        (f"MA{fast} > MA{mid} > MA{slow} 多頭排列", aligned),
        (f"MA{'/'.join(str(period) for period in config.slope_mas)} 斜率為正", slope_ok),
        (f"收盤站上 MA{support}（{support_value:.2f}）", above_support),
        (f"扣低抵高：現價 > {support} 日前收盤（{deduct_price:.2f}）", deduct_ok),
    )
    if aligned and slope_ok and above_support:
        status, detail = STATUS_PASS, f"均線多頭排列且站上上揚的 MA{support}"
    elif above_support:
        status, detail = STATUS_WARN, f"站上 MA{support} 但未完成多頭排列或均線未全數上揚"
    else:
        status, detail = STATUS_FAIL, f"收盤未站上 MA{support}（戒律 1：未站上月線不做多）"

    return StepResult(index=4, name=STEP_NAMES[3], status=status, detail=detail, checks=checks)


def _step_volume(df: pd.DataFrame) -> StepResult:
    """步驟 5：量價關係（攻擊量、價漲量增、避開高檔爆量收跌）。

    Args:
        df: 已計算指標的 DataFrame。

    Returns:
        步驟 5 的檢核結果。
    """
    volume = _value(df, "volume")
    prev_volume = _value(df, "volume", -2)
    vol_mult = _value(df, "vol_mult")
    change_pct = _value(df, "change_pct")

    attack_volume = _is_attack_volume(df)
    price_up_volume_up = change_pct > 0.0 and volume > prev_volume
    blow_off_risk = vol_mult >= BLOW_OFF_VOLUME_MULT and change_pct <= 0.0

    checks = (
        ("攻擊量成立（> 昨量 1.3 倍 或 > 5 日均量 1.2 倍）", attack_volume),
        ("價漲量增（收盤上漲且量大於昨日）", price_up_volume_up),
        (f"未出現爆量（{BLOW_OFF_VOLUME_MULT:.0f} 倍均量）收跌的出貨量警訊", not blow_off_risk),
    )
    if attack_volume and price_up_volume_up and not blow_off_risk:
        status, detail = STATUS_PASS, f"攻擊量配合價漲量增（量能倍數 {vol_mult:.2f}）"
    elif blow_off_risk:
        status, detail = STATUS_FAIL, f"高檔爆量收跌（量能倍數 {vol_mult:.2f}），疑為主力出貨量"
    else:
        status, detail = STATUS_WARN, f"量能不足或價量未同步（量能倍數 {vol_mult:.2f}）"

    return StepResult(index=5, name=STEP_NAMES[4], status=status, detail=detail, checks=checks)


def _step_indicator(df: pd.DataFrame) -> StepResult:
    """步驟 6：指標（KD(5,3,3)、MACD(10,20,10)、RSI(14) 過熱濾網）。

    朱家泓的指標只用 KD 與 MACD，**不使用布林通道**（布林通道屬
    ``tw-stock-radar`` 的條件，已從本流程移除）。
    ADX(14) > 20 已是所有訊號的必備條件，不再重複當步驟；改成有過濾力的
    「RSI(14) < 70 未過熱」作為第三步檢核（過熱會把整步降為警戒）。

    Args:
        df: 已計算指標的 DataFrame（需有 ``kd_k``／``kd_d``／``macd_hist``／``rsi``）。

    Returns:
        步驟 6 的檢核結果。
    """
    k = _value(df, "kd_k")
    d = _value(df, "kd_d")
    k_prev = _value(df, "kd_k", -2)
    d_prev = _value(df, "kd_d", -2)
    hist = _value(df, "macd_hist")
    hist_prev = _value(df, "macd_hist", -2)
    rsi_value = _value(df, "rsi")

    k_up = k > k_prev
    golden_cross = k_prev <= d_prev and k > d
    kd_long_ok = (k > d) or k_up or golden_cross
    kd_bearish = (k < d) and not k_up
    macd_ok = hist > hist_prev
    rsi_ok = rsi_value == rsi_value and rsi_value < indicators.RSI_OVERBOUGHT

    checks = (
        ("KD(5,3,3)：K > D、K 向上、黃金交叉三擇一", kd_long_ok),
        ("MACD(10,20,10)：柱狀體較前日走強（紅柱延長／綠柱縮短）", macd_ok),
        (
            f"RSI({indicators.RSI_PERIOD}) < {indicators.RSI_OVERBOUGHT:.0f} 未過熱（實際 {rsi_value:.1f}）"
            if rsi_value == rsi_value
            else f"RSI({indicators.RSI_PERIOD}) < {indicators.RSI_OVERBOUGHT:.0f} 未過熱",
            rsi_ok,
        ),
    )
    rsi_text = f"RSI {rsi_value:.1f}" if rsi_value == rsi_value else "RSI 無法計算"
    if kd_long_ok and macd_ok and rsi_ok:
        status = STATUS_PASS
        detail = f"指標同向偏多（K={k:.1f}、D={d:.1f}、柱狀體 {hist:+.3f}、{rsi_text}）"
    elif kd_bearish and not macd_ok:
        status = STATUS_FAIL
        detail = f"指標轉弱（KD 空排且 K 向下、MACD 柱狀體走弱、{rsi_text}）"
    else:
        status = STATUS_WARN
        detail = f"指標分歧或已過熱（K={k:.1f}、D={d:.1f}、柱狀體 {hist:+.3f}、{rsi_text}）"

    return StepResult(index=6, name=STEP_NAMES[5], status=status, detail=detail, checks=checks)


# ---------------------------------------------------------------------------
# 步驟 7：決策彙總與對外入口
# ---------------------------------------------------------------------------


def _decide(steps: Sequence[StepResult]) -> tuple[str, int]:
    """依步驟 1～6 的結果決定 GO／等待／NO-GO 與評分。

    Args:
        steps: 步驟 1～6 的檢核結果。

    Returns:
        ``(決策, 評分)``；評分為逐項檢核通過率（0～100）。
    """
    passed = sum(1 for step in steps if step.status == STATUS_PASS)
    total_checks = sum(len(step.checks) for step in steps)
    ok_checks = sum(1 for step in steps for _, ok in step.checks if ok)
    score = int(round(ok_checks / total_checks * 100.0)) if total_checks else 0
    trend_bull = bool(steps) and steps[0].status == STATUS_PASS

    if passed == len(steps):
        return DECISION_GO, score
    if trend_bull and passed >= 4:
        return DECISION_WAIT, score
    return DECISION_NO_GO, score


def _decision_step(steps: Sequence[StepResult], decision: str) -> StepResult:
    """建立步驟 7 的檢核結果。

    Args:
        steps: 步驟 1～6 的檢核結果。
        decision: ``_decide`` 產生的決策文字。

    Returns:
        步驟 7 的檢核結果。
    """
    passed = sum(1 for step in steps if step.status == STATUS_PASS)
    trend_bull = bool(steps) and steps[0].status == STATUS_PASS
    checks = (
        (f"步驟 1～6 全部通過（實際 {passed}/{len(steps)}）", passed == len(steps)),
        ("通過步驟數達 4 步以上", passed >= 4),
        ("步驟 1 趨勢為多頭", trend_bull),
    )
    status = {DECISION_GO: STATUS_PASS, DECISION_WAIT: STATUS_WARN}.get(decision, STATUS_FAIL)
    detail = f"決策：{decision}（通過 {passed}/{len(steps)} 步）"
    return StepResult(index=7, name=STEP_NAMES[6], status=status, detail=detail, checks=checks)


def _empty_result(config: "MarketConfig", reason: str) -> PipelineResult:
    """建立 NO-GO 的空結果（資料不足或計算失敗時使用）。

    Args:
        config: 市場參數。
        reason: 失敗原因文字。

    Returns:
        七個步驟皆標示 ➖ 的 ``PipelineResult``。
    """
    steps = tuple(
        StepResult(index=index, name=name, status=STATUS_SKIP, detail=reason)
        for index, name in enumerate(STEP_NAMES, start=1)
    )
    return PipelineResult(
        steps=steps,
        decision=DECISION_NO_GO,
        score=0,
        stop_loss_fixed=float("nan"),
        stop_loss_ma=float("nan"),
        key_ma=config.support_ma,
        notes=(reason,),
    )


def evaluate_pipeline(df: pd.DataFrame, config: "MarketConfig") -> PipelineResult:
    """執行完整的 7 步進場檢核。

    Args:
        df: 已由 ``indicators.add_indicators`` 計算指標的 DataFrame。
        config: 市場參數（決定均線體系與關鍵均線）。

    Returns:
        ``PipelineResult``；資料不足或計算失敗時回傳 NO-GO 的空結果。
    """
    try:
        if df is None or df.empty:
            return _empty_result(config, "資料不足，無法進行 7 步檢核")

        swings = indicators.swing_points(df)
        pivots = indicators.pivot_points(df)
        steps: list[StepResult] = [
            _step_trend(pivots),
            _step_position(df, swings, config),
            _step_kline(df, config),
            _step_ma(df, config),
            _step_volume(df),
            _step_indicator(df),
        ]
        decision, score = _decide(steps)
        steps.append(_decision_step(steps, decision))

        close = _value(df, "close")
        key_ma = config.support_ma
        ma_stop = _value(df, f"ma{key_ma}")
        fixed_stop = close * (1.0 - STOP_LOSS_PCT) if close == close else float("nan")

        notes: list[str] = [
            f"停損雙軌擇一並以收盤確認：固定停損 {fixed_stop:.2f}（−{STOP_LOSS_PCT:.0%}）"
            f"或收盤跌破 MA{key_ma}（{ma_stop:.2f}）",
            "本檢核僅為技術面機械化條件，不構成投資建議。",
        ]

        return PipelineResult(
            steps=tuple(steps),
            decision=decision,
            score=score,
            stop_loss_fixed=fixed_stop,
            stop_loss_ma=ma_stop,
            key_ma=key_ma,
            notes=tuple(notes),
        )
    except Exception as exc:  # 單檔檢核失敗不影響頁面其他區塊
        logger.warning("7 步進場檢核失敗：%s", exc)
        return _empty_result(config, f"檢核失敗：{exc}")
