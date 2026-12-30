"""TW stock / US stock screener｜Streamlit 選股頁面。

功能：
- 自選股清單可增刪（存於 settings.yaml，並以 session_state 暫存）。
- 按六大分類篩選（多方：多頭排列／低檔起漲／回後買上漲；空方：空頭排列／月線壓力／高檔起跌）。
- 點選表格任一列顯示 K 線圖 + 均線 + 布林通道 + 成交量 + ADX，以及觸發條件明細。
- 顯示 ADX、量能倍數、候選標籤。
- 明細面板附「7 步進場檢核（朱家泓）」：趨勢→位置→K 線→均線→量價→指標→決策彙總。

啟動方式：
    streamlit run streamlit_app.py
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots

import fetcher
import indicators
import pipeline
import screener
import universe

logger = logging.getLogger(__name__)

#: 設定檔路徑（與 GitHub Actions 共用同一份自選股清單）
SETTINGS_PATH: Path = Path(__file__).resolve().parent / "settings.yaml"
#: 頁面市場選項（顯示文字 → 市場代碼）
MARKET_OPTIONS: dict[str, str] = {"台股": screener.MARKET_TW, "美股": screener.MARKET_US}
#: 掃描範圍選項（顯示文字 → 是否併入候選池）
SCOPE_OPTIONS: dict[str, bool] = {
    "自選股清單": False,
    "自選股清單＋全市場候選池": True,
}
#: 各均線的繪圖顏色
MA_COLORS: dict[int, str] = {
    5: "#f39c12",
    10: "#3498db",
    20: "#9b59b6",
    50: "#16a085",
    60: "#e67e22",
    200: "#c0392b",
}
#: 快取有效秒數（10 分鐘）
CACHE_TTL_SECONDS: int = 600
#: 下拉選單的空白選項
PLACEHOLDER: str = "（請選擇個股）"


# ---------------------------------------------------------------------------
# 資料存取
# ---------------------------------------------------------------------------


def _cell(row: pd.Series, key: str) -> str:
    """安全取出 DataFrame 某列的文字值（NaN／None 視為空字串）。

    Args:
        row: 表格的一列。
        key: 欄位名稱。

    Returns:
        去除前後空白的字串。
    """
    value = row.get(key, "")
    if value is None:
        return ""
    if isinstance(value, float) and pd.isna(value):
        return ""
    text = str(value).strip()
    return "" if text.lower() in {"nan", "none", "<na>"} else text


def load_watchlists() -> dict[str, pd.DataFrame]:
    """從 settings.yaml 載入台股／美股自選股清單。

    Returns:
        ``{市場代碼: DataFrame(代碼, 名稱)}``。
    """
    settings = screener.load_settings(SETTINGS_PATH)
    frames: dict[str, pd.DataFrame] = {}
    for market in (screener.MARKET_TW, screener.MARKET_US):
        watchlist = screener.get_watchlist(settings, market)
        frames[market] = pd.DataFrame(
            {"代碼": list(watchlist.keys()), "名稱": list(watchlist.values())},
            columns=["代碼", "名稱"],
        )
    return frames


def load_pool_config() -> dict[str, Any]:
    """讀取 settings.yaml 的候選池設定（讀不到時全部使用預設值）。

    Returns:
        ``screener.get_universe_config`` 的正規化結果。
    """
    try:
        settings = screener.load_settings(SETTINGS_PATH)
    except Exception as exc:  # 設定檔壞掉也要能開頁面
        logger.warning("讀取 settings.yaml 失敗，候選池使用預設值：%s", exc)
        settings = {}
    return screener.get_universe_config(settings)


def persist_watchlist(market: str, watchlist: dict[str, str]) -> bool:
    """把單一市場的自選股清單寫回 settings.yaml。

    Args:
        market: ``TW`` 或 ``US``。
        watchlist: ``{代碼: 名稱}``。

    Returns:
        寫入成功為 True。
    """
    settings = screener.load_settings(SETTINGS_PATH)
    container = settings.get("watchlist")
    if not isinstance(container, dict):
        container = {}
    container[str(market).lower()] = watchlist
    settings["watchlist"] = container
    return screener.save_settings(settings, SETTINGS_PATH)


def clean_watchlist(frame: pd.DataFrame, market: str) -> tuple[list[str], dict[str, str]]:
    """把頁面上的編輯結果轉為正規化清單（自動補 .TW、去重）。

    Args:
        frame: 含「代碼」、「名稱」兩欄的 DataFrame。
        market: ``TW`` 或 ``US``。

    Returns:
        ``(代碼清單, {代碼: 名稱})``。
    """
    tickers: list[str] = []
    names: dict[str, str] = {}
    if frame is None or frame.empty:
        return tickers, names

    for _, row in frame.iterrows():
        symbol = screener.normalize_symbol(_cell(row, "代碼"), market)
        if not symbol or symbol in names:
            continue
        name = _cell(row, "名稱") or symbol
        tickers.append(symbol)
        names[symbol] = name
    return tickers, names


def format_amount(value: float) -> str:
    """把金額格式化為易讀的中文單位。

    Args:
        value: 金額（台幣或美元）。

    Returns:
        例如 ``3.25 億``、``5200 萬``。
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "－"
    if pd.isna(number):
        return "－"
    if abs(number) >= 1e8:
        return f"{number / 1e8:.2f} 億"
    if abs(number) >= 1e4:
        return f"{number / 1e4:.0f} 萬"
    return f"{number:.0f}"


@st.cache_data(ttl=CACHE_TTL_SECONDS, show_spinner=False)
def run_scan(
    market: str,
    tickers: tuple[str, ...],
    name_items: tuple[tuple[str, str], ...],
) -> list[dict[str, Any]]:
    """執行選股（結果快取 10 分鐘，避免重複打 yfinance）。

    Args:
        market: ``TW`` 或 ``US``。
        tickers: 股票代碼元組。
        name_items: ``((代碼, 名稱), ...)``，供快取雜湊使用。

    Returns:
        選股結果（Signal.as_dict() 的清單）。
    """
    name_map = {symbol: name for symbol, name in name_items}
    signals = screener.screen_tickers(list(tickers), market, name_map=name_map, use_cache=True)
    screener.mark_stock_futures(signals, market)  # 台股：標記是否有個股期貨（期交所標的）
    return [signal.as_dict() for signal in signals]


@st.cache_data(ttl=CACHE_TTL_SECONDS, show_spinner=False)
def load_chart_frame(symbol: str, market: str) -> pd.DataFrame:
    """取得單一股票的 OHLCV + 指標（供 K 線圖使用）。

    Args:
        symbol: 股票代碼。
        market: ``TW`` 或 ``US``。

    Returns:
        已計算指標的 DataFrame；取不到資料時為空 DataFrame。
    """
    config = screener.get_config(market)
    data = fetcher.fetch_ohlcv([symbol], period="1y", use_cache=True)
    frame = data.get(symbol)
    if frame is None or frame.empty:
        return pd.DataFrame()
    return indicators.add_indicators(frame, ma_periods=config.ma_periods)


# ---------------------------------------------------------------------------
# 繪圖
# ---------------------------------------------------------------------------


def make_chart(
    frame: pd.DataFrame,
    config: screener.MarketConfig,
    title: str,
    bars: int = 120,
    show_bollinger: bool = True,
) -> go.Figure:
    """建立 K 線 + 均線 + 成交量 + ADX 的三層圖表。

    Args:
        frame: 已計算指標的 DataFrame。
        config: 市場參數（決定均線週期與 ADX 門檻線）。
        title: 圖表標題。
        bars: 顯示最近幾根 K 棒。
        show_bollinger: 是否顯示布林通道。

    Returns:
        Plotly Figure。
    """
    view = frame.iloc[-bars:].copy() if len(frame) > bars else frame.copy()
    # 價格軸使用類別軸（略過非交易日），因此把日期轉為字串
    x_values = [ts.strftime("%Y-%m-%d") if hasattr(ts, "strftime") else str(ts) for ts in view.index]
    if config.market == screener.MARKET_TW:
        up_color, down_color = "#d32f2f", "#2e7d32"  # 台股慣例：紅漲綠跌
    else:
        up_color, down_color = "#26a69a", "#ef5350"  # 美股慣例：綠漲紅跌

    fig = make_subplots(
        rows=3,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.04,
        row_heights=[0.58, 0.20, 0.22],
    )

    fig.add_trace(
        go.Candlestick(
            x=x_values,
            open=view["open"],
            high=view["high"],
            low=view["low"],
            close=view["close"],
            name="K線",
            increasing_line_color=up_color,
            increasing_fillcolor=up_color,
            decreasing_line_color=down_color,
            decreasing_fillcolor=down_color,
        ),
        row=1,
        col=1,
    )

    for period in config.ma_periods:
        column = f"ma{period}"
        if column in view.columns:
            fig.add_trace(
                go.Scatter(
                    x=x_values,
                    y=view[column],
                    name=f"MA{period}",
                    mode="lines",
                    line=dict(width=1.4, color=MA_COLORS.get(period, "#7f8c8d")),
                ),
                row=1,
                col=1,
            )

    if show_bollinger and "bb_upper" in view.columns:
        fig.add_trace(
            go.Scatter(
                x=x_values,
                y=view["bb_upper"],
                name="布林上軌",
                mode="lines",
                line=dict(width=1.0, dash="dot", color="#95a5a6"),
            ),
            row=1,
            col=1,
        )
        fig.add_trace(
            go.Scatter(
                x=x_values,
                y=view["bb_lower"],
                name="布林下軌",
                mode="lines",
                line=dict(width=1.0, dash="dot", color="#95a5a6"),
                fill="tonexty",
                fillcolor="rgba(149, 165, 166, 0.12)",
                showlegend=False,
            ),
            row=1,
            col=1,
        )

    volume_colors = [
        up_color if float(row.close) >= float(row.open) else down_color
        for row in view.itertuples()
    ]
    fig.add_trace(
        go.Bar(
            x=x_values,
            y=view["volume"],
            name="成交量",
            marker_color=volume_colors,
            showlegend=False,
        ),
        row=2,
        col=1,
    )
    if "vol_ma20" in view.columns:
        fig.add_trace(
            go.Scatter(
                x=x_values,
                y=view["vol_ma20"],
                name="20日均量",
                mode="lines",
                line=dict(width=1.2, color="#f39c12"),
            ),
            row=2,
            col=1,
        )

    if "adx" in view.columns:
        fig.add_trace(
            go.Scatter(
                x=x_values,
                y=view["adx"],
                name=f"ADX({indicators.ADX_PERIOD})",
                mode="lines",
                line=dict(width=1.5, color="#8e44ad"),
            ),
            row=3,
            col=1,
        )
    fig.add_hline(
        y=config.adx_threshold,
        line=dict(width=1.0, dash="dash", color="#bdc3c7"),
        row=3,
        col=1,
        annotation_text=f"ADX 門檻 {config.adx_threshold:.0f}",
        annotation_position="bottom right",
        annotation_font_size=10,
    )

    fig.update_layout(
        title=title,
        height=780,
        margin=dict(l=10, r=10, t=60, b=10),
        template="plotly_white",
        hovermode="x unified",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
        xaxis_rangeslider_visible=False,
        bargap=0.15,
    )
    fig.update_xaxes(type="category", nticks=10, showgrid=False)
    fig.update_yaxes(title_text="價格", row=1, col=1)
    fig.update_yaxes(title_text="成交量", row=2, col=1)
    fig.update_yaxes(title_text="ADX", row=3, col=1, range=[0, 70])
    return fig


# ---------------------------------------------------------------------------
# 個股明細（K 線圖 + 觸發條件）
# ---------------------------------------------------------------------------


def render_detail(symbol: str, market: str, results: list[dict[str, Any]]) -> None:
    """顯示單一股票的 K 線圖、指標數據與觸發條件明細。

    Args:
        symbol: 股票代碼。
        market: ``TW`` 或 ``US``。
        results: 目前畫面上的選股結果。
    """
    config = screener.get_config(market)
    symbol_results = [item for item in results if item["symbol"] == symbol]
    name = str(symbol_results[0]["name"]) if symbol_results else symbol

    st.divider()
    st.subheader(f"{name}（{symbol}）")

    with st.spinner("載入歷史資料與指標…"):
        frame = load_chart_frame(symbol, market)
    if frame.empty:
        st.error("無法取得此股票的歷史資料，請確認代碼是否正確（台股上市 .TW、上櫃 .TWO）。")
        return

    last = frame.iloc[-1]
    try:
        close = float(last["close"])
    except (TypeError, ValueError):
        close = float("nan")
    try:
        change_pct = float(last["change_pct"])
    except (TypeError, ValueError):
        change_pct = float("nan")
    try:
        adx_value = float(last["adx"])
    except (TypeError, ValueError):
        adx_value = float("nan")
    try:
        vol_mult_value = float(last["vol_mult"])
    except (TypeError, ValueError):
        vol_mult_value = float("nan")
    try:
        turnover_value = float(last["turnover_ma20"])
    except (TypeError, ValueError):
        turnover_value = float("nan")

    metrics = st.columns(5)
    metrics[0].metric("收盤", f"{close:.2f}" if pd.notna(close) else "－")
    metrics[1].metric("漲幅", f"{change_pct:+.2f}%" if pd.notna(change_pct) else "－")
    metrics[2].metric(
        f"ADX({indicators.ADX_PERIOD})",
        f"{adx_value:.1f}" if pd.notna(adx_value) else "－",
        help="所有訊號的必備條件：ADX(14) > 20",
    )
    metrics[3].metric(
        "量能倍數",
        f"{vol_mult_value:.2f}" if pd.notna(vol_mult_value) else "－",
        help="今日成交量 / 20 日均量",
    )
    metrics[4].metric(
        "20日均成交金額",
        format_amount(turnover_value),
        help=f"流動性門檻：{format_amount(config.min_turnover)}",
    )
    st.caption(
        f"最後交易日：{frame.index[-1].strftime('%Y-%m-%d')}｜"
        f"流動性門檻 {format_amount(config.min_turnover)}｜"
        f"ADX 門檻 {config.adx_threshold:.0f}"
    )

    controls = st.columns([1, 2])
    with controls[0]:
        show_bollinger = st.checkbox("顯示布林通道", value=True, key=f"boll_{symbol}")
    max_bars = min(250, len(frame))
    with controls[1]:
        if max_bars > 60:
            bars = st.slider(
                "顯示 K 棒數量",
                min_value=60,
                max_value=int(max_bars),
                value=int(min(120, max_bars)),
                step=10,
                key=f"bars_{symbol}",
            )
        else:
            bars = int(max_bars)

    figure = make_chart(frame, config, f"{name} {symbol}", bars=bars, show_bollinger=show_bollinger)
    st.plotly_chart(figure, width="stretch")

    st.markdown("#### 觸發條件明細")
    if not symbol_results:
        st.info("此股票目前不在選股結果中（可能未通過 ADX／流動性門檻，或不符合任一分類）。")
    for item in symbol_results:
        tags = "、".join(item["tags"]) if item["tags"] else "無"
        decision = (
            f"　🎯 7 步檢核：{item['pipeline_decision']}（{item['pipeline_score']}/100）"
            if item.get("pipeline_decision")
            else ""
        )
        futures = "　📜期貨" if item.get("has_futures") else ""
        st.markdown(
            f"**【{item['category']}】**（{item['direction']}）　🏷️ 候選標籤：{tags}{decision}{futures}"
        )
        for trigger in item["triggers"]:
            st.markdown(f"- ✅ {trigger}")

    pipeline_result = pipeline.evaluate_pipeline(frame, config)
    with st.expander(
        f"7 步進場檢核（朱家泓）：{pipeline_result.decision}｜評分 {pipeline_result.score}/100",
        expanded=False,
    ):
        st.dataframe(
            pd.DataFrame(pipeline_result.as_rows()),
            width="stretch",
            hide_index=True,
        )
        for step in pipeline_result.steps:
            st.markdown(f"{step.status} **步驟 {step.index}｜{step.name}**：{step.detail}")
            for label, ok in step.checks:
                st.markdown(f"　- {'✔' if ok else '✘'} {label}")
        for note in pipeline_result.notes:
            st.caption(note)
        st.caption("此區塊僅為技術面機械化檢核，未使用任何 AI 判斷，也不構成投資建議。")


# ---------------------------------------------------------------------------
# 規則說明（尚未掃描時的預設畫面）
# ---------------------------------------------------------------------------


def render_methodology() -> None:
    """顯示選股邏輯與必備條件說明。"""
    st.markdown("### 選股邏輯")
    left, right = st.columns(2)

    with left:
        st.markdown(
            "**台股（均線體系 5/10/20/60）**\n"
            "- 多頭排列：MA5>MA10>MA20、收盤>MA20、MA20 斜率正\n"
            "- 低檔起漲：MA5/10/20/60 四線寬度 ≤ 6%、收盤站上全均線、今日量 > 20 日均量 1.5 倍\n"
            "- 回後買上漲：回檔守 MA20 且不破前低、縮量回檔、紅 K 收復 MA5、突破前日高、"
            "今日量 > 回檔均量 1.2 倍\n"
            "- 空頭排列：MA5<MA10<MA20、收盤<MA20、MA20 斜率負\n"
            "- 月線壓力：反彈觸及 MA20 受阻、今日量 < 20 日均量\n"
            "- 高檔起跌：創 20 日高後收盤跌破前日低、今日量 > 20 日均量 1.5 倍"
        )
    with right:
        st.markdown(
            "**美股（均線體系 5/10/20 排列、MA50 季線為多空分界、MA200 年線濾網）**\n"
            "- 多頭排列：MA5>MA10>MA20、收盤>MA50、MA20 斜率正、收盤>MA200（年線濾網）\n"
            "- 低檔起漲：MA20 走平轉上、MA5>MA10、收盤站上 MA50、今日量 > 20 日均量 1.5 倍\n"
            "- 回後買上漲：回檔守 MA50 且不破前低、縮量回檔、收盤 > 前日高、漲幅 > 2%、"
            "收盤 > MA5、今日量 > 回檔均量 1.2 倍\n"
            "- 空頭排列：MA5<MA10<MA20、收盤<MA50、MA20 斜率負、收盤<MA200（年線濾網）\n"
            "- 月線壓力：反彈觸及 MA50 受阻\n"
            "- 高檔起跌：創 20 日高後收盤跌破前日低、今日量 > 20 日均量 1.5 倍"
        )

    st.markdown(
        "**必備條件（不滿足則不輸出）**\n"
        "- ADX(14) > 20\n"
        "- 流動性：台股 20 日均成交金額 ≥ 5000 萬台幣且股價 > 10 元；"
        "美股 20 日平均美元成交額 ≥ 2000 萬美元且股價 > 5 美元\n"
        "- 多方訊號需再通過「7 步進場檢核（朱家泓）」決策為 GO 或 等待（空方不套用；"
        "步驟 1 用已確認的 pivot、步驟 2 距近 60 日低點漲幅 ≤ 45%／50%、步驟 6 加 RSI(14)<70 過熱濾網）\n"
        "\n"
        "**候選標籤（附加於推播與表格）**\n"
        "- 隔日沖候選：符合「回後買上漲」或「低檔起漲」或布林收斂突破或爆量突破"
        "（漲幅 > 3% 且量 > 20 日均量 2 倍）\n"
        "- 當沖候選（做多）：符合「多頭排列」且當日漲幅 > 2% 且量 > 1.5 倍均量且收盤 > 前日高\n"
        "- 當沖候選（做空）：符合「高檔起跌」或「月線壓力」且當日跌幅 > 2% 且量放大且收盤 < 前日低"
    )
    st.caption("完整的門檻落地定義請見 .clinerules/01-project-rules.md 的「實作備註（門檻落地定義）」。")


# ---------------------------------------------------------------------------
# 左側欄
# ---------------------------------------------------------------------------


def render_sidebar() -> dict[str, Any]:
    """渲染左側欄：市場選擇、自選股編輯、掃描範圍、分類篩選、開始選股按鈕。

    Returns:
        包含 ``market``、``market_label``、``watchlist_frame``、``categories``、
        ``use_universe``、``scope``、``start`` 的字典。
    """
    if "watchlists" not in st.session_state:
        st.session_state["watchlists"] = load_watchlists()
    if "editor_version" not in st.session_state:
        st.session_state["editor_version"] = 0

    empty_frame = pd.DataFrame({"代碼": [], "名稱": []})

    with st.sidebar:
        st.header("市場與自選股")
        market_label = st.radio(
            "市場",
            list(MARKET_OPTIONS.keys()),
            horizontal=True,
            key="market_label",
        )
        market = MARKET_OPTIONS[market_label]

        st.subheader(f"{market_label}自選股清單")
        st.caption(
            "可直接在表格新增／刪除列。台股上市寫 2330.TW、上櫃寫 6488.TWO"
            "（只寫 2330 會自動補 .TW）；美股寫 AAPL。"
        )
        frame = st.session_state["watchlists"].get(market, empty_frame)
        edited = st.data_editor(
            frame,
            num_rows="dynamic",
            width="stretch",
            hide_index=True,
            key=f"watchlist_editor_{market}_{st.session_state['editor_version']}",
            column_config={
                "代碼": st.column_config.TextColumn("代碼", help="台股 2330.TW／6488.TWO；美股 AAPL"),
                "名稱": st.column_config.TextColumn("名稱", help="顯示用名稱，可留空（留空顯示代碼）"),
            },
        )

        save_col, reset_col = st.columns(2)
        with save_col:
            save_clicked = st.button(
                "💾 儲存清單",
                width="stretch",
                help="寫回 settings.yaml（GitHub Actions 每日推播也會讀這份清單）",
            )
        with reset_col:
            reset_clicked = st.button(
                "↩️ 還原",
                width="stretch",
                help="放棄目前編輯，重新讀取 settings.yaml",
            )

        if reset_clicked:
            st.session_state["watchlists"] = load_watchlists()
            st.session_state["editor_version"] += 1
            st.session_state["flash"] = ("success", "已重新讀取 settings.yaml 的自選股清單。")
            st.rerun()

        if save_clicked:
            tickers, names = clean_watchlist(edited, market)
            if not tickers:
                st.warning("沒有可儲存的代碼，請確認「代碼」欄位是否填寫。")
            else:
                watchlist = {symbol: names[symbol] for symbol in tickers}
                saved = persist_watchlist(market, watchlist)
                st.session_state["watchlists"][market] = pd.DataFrame(
                    {"代碼": tickers, "名稱": [names[symbol] for symbol in tickers]}
                )
                st.session_state["editor_version"] += 1
                if saved:
                    st.session_state["flash"] = (
                        "success",
                        f"已儲存 {len(watchlist)} 檔{market_label}自選股到 settings.yaml。",
                    )
                else:
                    st.session_state["flash"] = (
                        "warning",
                        f"寫入 settings.yaml 失敗，本次修改的 {len(watchlist)} 檔只保留在目前的瀏覽工作階段。",
                    )
                st.rerun()

        st.divider()
        st.subheader("掃描範圍")
        pool_config = load_pool_config()
        scope = st.radio(
            "要掃描哪些股票",
            list(SCOPE_OPTIONS.keys()),
            index=1 if pool_config["enabled"] else 0,
            key="scan_scope",
            help="「自選股清單」最快（數十秒）；「＋全市場候選池」會把台股上市＋上櫃全部個股"
            "（約 2000 檔）或美股全市場普通股（約 5500 檔，NYSE／NASDAQ）一起掃，第一次約需數分鐘。",
        )
        use_universe = SCOPE_OPTIONS[scope]
        status = universe.cache_status(market, float(pool_config["cache_hours"]))
        if status is None:
            st.caption(
                f"{market_label}候選池：尚未下載（第一次選全市場時會自動抓取，約 0.3～3 秒）"
            )
        else:
            stale_note = "，已過期（下次掃描時自動更新）" if status["stale"] else ""
            st.caption(
                f"{market_label}候選池：{status['count']:,} 檔｜清單更新時間 {status['updated']}{stale_note}"
            )
        if st.button(
            "🔄 更新候選池清單",
            width="stretch",
            help="立刻重新抓取台股代號清單／美股全市場代號目錄（不必等 24 小時快取過期）",
        ):
            with st.spinner(f"正在更新{market_label}候選池清單…"):
                refreshed = universe.get_universe(market, pool_config, force=True)
            if refreshed:
                st.session_state["flash"] = (
                    "success",
                    f"已更新{market_label}候選池清單，共 {len(refreshed):,} 檔。",
                )
            else:
                st.session_state["flash"] = (
                    "warning",
                    f"更新{market_label}候選池清單失敗（網路或資料源問題），稍後再試。",
                )
            st.rerun()

        st.divider()
        st.subheader("分類篩選")
        categories = st.multiselect(
            "要顯示的分類（不選＝全部）",
            list(screener.CATEGORIES),
            default=[],
            key="category_filter",
        )
        start = st.button("🚀 開始選股", type="primary", width="stretch")

    return {
        "market": market,
        "market_label": market_label,
        "watchlist_frame": edited,
        "categories": categories,
        "use_universe": use_universe,
        "scope": scope,
        "start": start,
    }


# ---------------------------------------------------------------------------
# 主程式
# ---------------------------------------------------------------------------


def build_result_table(results: list[dict[str, Any]]) -> pd.DataFrame:
    """把選股結果轉為頁面表格。

    Args:
        results: 選股結果（Signal.as_dict() 的清單）。

    Returns:
        含中文欄位的 DataFrame。
    """
    rows = [
        {
            "分類": item["category"],
            "方向": item["direction"],
            "代碼": item["symbol"],
            "名稱": item["name"],
            "收盤": round(float(item["close"]), 2),
            "漲幅%": round(float(item["change_pct"]), 2),
            "ADX": round(float(item["adx"]), 1),
            "量能倍數": round(float(item["vol_mult"]), 2),
            "7步": (
                f"{item['pipeline_decision']} {item['pipeline_score']}"
                if item.get("pipeline_decision")
                else "－"
            ),
            "候選標籤": "、".join(item["tags"]),
            "期貨": "📜" if item.get("has_futures") else "",
            "觸發條件": " + ".join(item["triggers"]),
        }
        for item in results
    ]
    return pd.DataFrame(
        rows,
        columns=[
            "分類",
            "方向",
            "代碼",
            "名稱",
            "收盤",
            "漲幅%",
            "ADX",
            "量能倍數",
            "7步",
            "候選標籤",
            "期貨",
            "觸發條件",
        ],
    )


def result_column_config() -> dict[str, Any]:
    """回傳結果表格的欄位設定。

    Returns:
        ``st.dataframe`` 的 ``column_config``。
    """
    return {
        "分類": st.column_config.TextColumn("分類", width="small"),
        "方向": st.column_config.TextColumn("方向", width="small"),
        "代碼": st.column_config.TextColumn("代碼", width="small"),
        "名稱": st.column_config.TextColumn("名稱", width="small"),
        "收盤": st.column_config.NumberColumn("收盤", format="%.2f"),
        "漲幅%": st.column_config.NumberColumn("漲幅%", format="%.2f"),
        "ADX": st.column_config.NumberColumn("ADX", format="%.1f"),
        "量能倍數": st.column_config.NumberColumn("量能倍數", format="%.2f"),
        "7步": st.column_config.TextColumn("7步", width="small"),
        "候選標籤": st.column_config.TextColumn("候選標籤", width="medium"),
        "期貨": st.column_config.TextColumn("期貨", width="small"),
        "觸發條件": st.column_config.TextColumn("觸發條件", width="large"),
    }


def main() -> None:
    """Streamlit 頁面主程式。"""
    st.set_page_config(
        page_title="TW stock / US stock screener",
        page_icon="📈",
        layout="wide",
    )
    st.title("📈 TW stock / US stock screener")
    st.caption(
        "資料來源：yfinance（免費）｜選股邏輯：純技術面 Boolean 條件（朱家泓邏輯），不使用 AI｜"
        "本頁僅供技術面研究參考，不構成投資建議"
    )

    state = render_sidebar()
    market = str(state["market"])
    market_label = str(state["market_label"])
    categories: list[str] = list(state["categories"])

    flash = st.session_state.get("flash")
    if flash:
        del st.session_state["flash"]
        kind, message = flash
        if kind == "success":
            st.success(message)
        else:
            st.warning(message)

    if state["start"]:
        tickers, names = clean_watchlist(state["watchlist_frame"], market)
        scope_label = "自選股清單"
        if not tickers:
            st.warning("自選股清單是空的，請先在左側新增股票代碼。")
        else:
            if state["use_universe"]:
                pool_config = load_pool_config()
                if not pool_config["enabled"]:
                    st.warning(
                        "settings.yaml 的 universe.enabled 為 false，本次只掃自選股清單"
                        "（要掃全市場請把它改成 true）。"
                    )
                else:
                    with st.spinner(f"正在取得{market_label}候選池清單…"):
                        pool = universe.get_universe(market, pool_config)
                    if not pool:
                        st.warning(f"取得{market_label}候選池清單失敗，本次只掃自選股清單。")
                    else:
                        tickers, names = screener.merge_pool(market, tickers, names, pool)
                        scope_label = f"自選股清單＋候選池（+{len(pool):,} 檔）"
            with st.spinner(
                f"正在拉取 {len(tickers):,} 檔{market_label}資料並計算指標…"
                "（自選股約 10～60 秒；含全市場首次約需 1～12 分鐘，10 分鐘內重複按直接吃頁面快取）"
            ):
                results = run_scan(market, tuple(tickers), tuple(sorted(names.items())))
            st.session_state["scan"] = {
                "market": market,
                "results": results,
                "tickers": tickers,
                "scope": scope_label,
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }

    scan = st.session_state.get("scan")
    if not scan:
        st.info("👈 請在左側確認市場、掃描範圍與自選股清單，然後按「🚀 開始選股」。")
        render_methodology()
        return
    if scan["market"] != market:
        st.warning("左側已切換市場，請重新按「🚀 開始選股」以取得該市場的結果。")
        render_methodology()
        return

    all_results: list[dict[str, Any]] = list(scan["results"])
    results = [item for item in all_results if not categories or str(item["category"]) in categories]

    total = len(results)
    bull = sum(1 for item in results if item["direction"] == "多方")
    bear = total - bull
    top_adx = max((float(item["adx"]) for item in results), default=0.0)

    columns = st.columns(4)
    columns[0].metric("符合訊號", f"{total} 筆")
    columns[1].metric("多方", f"{bull} 筆")
    columns[2].metric("空方", f"{bear} 筆")
    columns[3].metric("最高 ADX", f"{top_adx:.1f}")
    st.caption(
        f"市場：{market_label}｜掃描範圍：{scan.get('scope', '自選股清單')}｜共掃 {len(scan['tickers']):,} 檔｜"
        f"掃描時間：{scan['time']}｜符合 {len(all_results)} 筆、目前顯示 {total} 筆｜頁面快取 10 分鐘"
    )

    if not all_results:
        st.info("目前沒有個股通過 ADX(14) > 20、流動性門檻與任一分類，可稍後再試或調整自選股清單。")
        render_methodology()
        return

    if not results:
        st.warning("目前的分類篩選條件下沒有結果，請調整左側「分類篩選」。")
        return

    table = build_result_table(results)
    st.subheader("選股結果")
    st.caption("點選表格任一列，即可在下方查看該股的 K 線圖、ADX、量能倍數與觸發條件明細。")

    selected_row: int | None = None
    try:
        event = st.dataframe(
            table,
            width="stretch",
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
            key="result_table",
            column_config=result_column_config(),
        )
        selection = getattr(event, "selection", None)
        rows = list(getattr(selection, "rows", []) or [])
        if rows:
            selected_row = int(rows[0])
    except TypeError:
        st.dataframe(
            table,
            width="stretch",
            hide_index=True,
            column_config=result_column_config(),
        )
        st.caption("目前 Streamlit 版本不支援點選列，請改用下方下拉選單選擇個股。")

    symbols = list(dict.fromkeys(str(item["symbol"]) for item in results))
    clicked_symbol: str | None = None
    if selected_row is not None and 0 <= selected_row < len(results):
        clicked_symbol = str(results[selected_row]["symbol"])

    options = [PLACEHOLDER] + symbols
    default_index = options.index(clicked_symbol) if clicked_symbol in options else 0
    chosen = st.selectbox(
        "個股明細",
        options,
        index=default_index,
        key=f"detail_select_{clicked_symbol or 'none'}",
    )
    symbol = str(chosen) if chosen != PLACEHOLDER else clicked_symbol

    if symbol:
        render_detail(symbol, market, results)


if __name__ == "__main__":
    main()
