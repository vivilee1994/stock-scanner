"""indicators 擴充與 7 步進場檢核的單元測試。

執行方式（不需網路、不需 API Key）::

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import dataclasses
import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import indicators  # noqa: E402
import notifier  # noqa: E402
import pipeline  # noqa: E402
import screener  # noqa: E402


def trend_frame(trend: float = 1.0, n: int = 260, seed: int = 3, wave_amp: float = 4.0) -> pd.DataFrame:
    """建立上漲（trend=1）或下跌（trend=-1）的合成 OHLCV。

    Args:
        trend: 1 為多頭、-1 為空頭。
        n: K 棒數量。
        seed: 亂數種子。
        wave_amp: 正弦波段振幅，越小越接近單調趨勢（測均線排列時用 0.3）。

    Returns:
        小寫欄位的 OHLCV DataFrame（DatetimeIndex）。
    """
    rng = np.random.default_rng(seed)
    index = pd.bdate_range("2024-01-01", periods=n)
    drift = np.linspace(0.0, 30.0 * trend, n)
    wave = wave_amp * np.sin(np.linspace(0.0, 10.0, n))
    close = 100.0 + drift + wave + rng.normal(0.0, 0.4, n)
    open_price = close - rng.normal(0.0, 0.3, n)
    open_price = np.minimum(open_price, close) if trend > 0 else np.maximum(open_price, close)
    high = np.maximum(open_price, close) + rng.uniform(0.1, 0.6, n)
    low = np.minimum(open_price, close) - rng.uniform(0.1, 0.6, n)
    volume = rng.uniform(1.2e6, 1.8e6, n)
    return pd.DataFrame(
        {
            "open": open_price,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        },
        index=index,
    )


def squeeze_frame(n: int = 240) -> pd.DataFrame:
    """建立「盤整且波動持續收斂 ＋ 最後一根帶量突破上軌」的合成資料。

    最後 85 根的振幅由 1.0 線性收斂到 0.02，確保前一日布林寬度落在近 80 日
    最低分位，最後一根再以 1.8 倍均量的長紅 K 突破上軌。

    Args:
        n: K 棒數量。

    Returns:
        小寫欄位的 OHLCV DataFrame。
    """
    rng = np.random.default_rng(11)
    index = pd.bdate_range("2024-01-01", periods=n)
    first = n - 85
    amplitude = np.linspace(1.0, 0.02, 85)
    tail = 100.0 + amplitude * np.sin(np.linspace(0.0, 12.0, 85)) + rng.normal(0.0, 0.02, 85) * amplitude
    head = 100.0 + 8.0 * np.sin(np.linspace(0.0, 10.0, first)) + rng.normal(0.0, 1.0, first)
    close = np.concatenate([head, tail])
    open_price = close - rng.normal(0.0, 0.05, n) * np.concatenate(
        [np.ones(first), np.maximum(amplitude, 0.05)]
    )
    high = np.maximum(open_price, close) + rng.uniform(0.02, 0.15, n)
    low = np.minimum(open_price, close) - rng.uniform(0.02, 0.15, n)
    volume = rng.uniform(1.0e6, 1.4e6, n)
    prev_close = close[-2]
    open_price[-1] = prev_close * 1.01
    close[-1] = prev_close * 1.06
    high[-1] = close[-1] * 1.004
    low[-1] = open_price[-1] * 0.997
    volume[-1] = volume[-21:-1].mean() * 1.8
    return pd.DataFrame(
        {
            "open": open_price,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        },
        index=index,
    )


class IndicatorTests(unittest.TestCase):
    """indicators 新增函式的測試。"""

    def test_add_indicators_adds_pipeline_columns(self) -> None:
        """add_indicators 必須補齊 KD／MACD／5 日均量欄位。"""
        frame = indicators.add_indicators(trend_frame(), ma_periods=(5, 10, 20, 60))
        for column in ("kd_k", "kd_d", "macd_dif", "macd_dea", "macd_hist", "vol_ma5"):
            self.assertIn(column, frame.columns, f"缺少欄位 {column}")

    def test_kd_values_within_0_to_100(self) -> None:
        """KD 值必須落在 0～100 之間。"""
        frame = trend_frame()
        k_value, d_value = indicators.kd(frame)
        self.assertTrue(((k_value.dropna() >= 0.0) & (k_value.dropna() <= 100.0)).all())
        self.assertTrue(((d_value.dropna() >= 0.0) & (d_value.dropna() <= 100.0)).all())

    def test_macd_hist_equals_dif_minus_dea(self) -> None:
        """柱狀體必須等於 DIF − DEA。"""
        frame = trend_frame()
        dif, dea, hist = indicators.macd(frame["close"])
        self.assertTrue(np.allclose((dif - dea).to_numpy(), hist.to_numpy()))

    def test_swing_points_alternate(self) -> None:
        """轉折點必須頭底交錯且位置遞增。"""
        frame = indicators.add_indicators(trend_frame(), ma_periods=(5, 10, 20, 60))
        swings = indicators.swing_points(frame)
        self.assertGreater(len(swings), 3)
        types = [item["type"] for item in swings]
        positions = [int(item["position"]) for item in swings]
        self.assertEqual(positions, sorted(positions))
        for previous, current in zip(types, types[1:]):
            self.assertNotEqual(previous, current)

    def test_swing_points_empty_input(self) -> None:
        """空 DataFrame 不得拋出例外。"""
        self.assertEqual(indicators.swing_points(pd.DataFrame()), [])

    def test_rsi_values_within_0_to_100(self) -> None:
        """RSI 必須落在 0～100 之間，且 add_indicators 會補上 rsi 欄位。"""
        frame = trend_frame()
        values = indicators.rsi(frame["close"]).dropna()
        self.assertFalse(values.empty)
        self.assertTrue(((values >= 0.0) & (values <= 100.0)).all())
        enriched = indicators.add_indicators(frame, ma_periods=(5, 10, 20, 60))
        self.assertIn("rsi", enriched.columns)

    def test_pivot_points_are_confirmed_only(self) -> None:
        """pivot_points 只回傳右側已確認（confirmed=True）的轉折點。"""
        frame = trend_frame()
        pivots = indicators.pivot_points(frame)
        self.assertGreater(len(pivots), 3)
        self.assertTrue(all(bool(item["confirmed"]) for item in pivots))
        positions = [int(item["position"]) for item in pivots]
        self.assertEqual(positions, sorted(positions))
        self.assertLess(max(positions), len(frame) - indicators.PIVOT_RIGHT)

    def test_pivot_points_empty_input(self) -> None:
        """空 DataFrame 不得拋出例外。"""
        self.assertEqual(indicators.pivot_points(pd.DataFrame()), [])


class SqueezeBreakoutTests(unittest.TestCase):
    """布林收斂突破（對齊 tw-stock-radar）的測試。"""

    def test_detects_breakout(self) -> None:
        """盤整收斂後帶量突破上軌必須被偵測到。"""
        config = screener.TW_CONFIG
        frame = indicators.add_indicators(squeeze_frame(), ma_periods=config.ma_periods)
        self.assertTrue(screener.is_bollinger_squeeze_breakout(frame, config))

    def test_no_breakout_in_steady_trend(self) -> None:
        """單純溫和上漲（無收斂）不得誤判為收斂突破。"""
        config = screener.TW_CONFIG
        frame = indicators.add_indicators(trend_frame(), ma_periods=config.ma_periods)
        self.assertFalse(screener.is_bollinger_squeeze_breakout(frame, config))

    def test_short_frame_returns_false(self) -> None:
        """K 棒不足時回傳 False 而非拋出例外。"""
        config = screener.US_CONFIG
        frame = indicators.add_indicators(trend_frame(n=100), ma_periods=config.ma_periods)
        self.assertFalse(screener.is_bollinger_squeeze_breakout(frame, config))


class PipelineTests(unittest.TestCase):
    """7 步進場檢核的測試。"""

    def test_decide_mapping(self) -> None:
        """_decide 的 GO／等待／NO-GO 對應必須正確。"""
        pass_step = pipeline.StepResult(index=1, name="通過", status=pipeline.STATUS_PASS, detail="")
        warn_step = pipeline.StepResult(index=2, name="警戒", status=pipeline.STATUS_WARN, detail="")

        decision, _ = pipeline._decide([pass_step] * 6)
        self.assertEqual(decision, pipeline.DECISION_GO)

        decision, _ = pipeline._decide([pass_step] * 5 + [warn_step])
        self.assertEqual(decision, pipeline.DECISION_WAIT)

        decision, _ = pipeline._decide([warn_step] * 6)
        self.assertEqual(decision, pipeline.DECISION_NO_GO)

        # 趨勢步驟非多頭時，即使通過 4 步也只能 NO-GO
        decision, _ = pipeline._decide([warn_step] + [pass_step] * 5)
        self.assertEqual(decision, pipeline.DECISION_NO_GO)

    def test_kline_step_works_without_ma5_column(self) -> None:
        """均線體系沒有 ma5 欄位時，步驟 3 仍須自行計算 5 日均線判斷突破。"""
        config = dataclasses.replace(screener.US_CONFIG, ma_periods=(20, 50, 200))
        frame = indicators.add_indicators(squeeze_frame(), ma_periods=config.ma_periods)
        self.assertNotIn("ma5", frame.columns)
        step = pipeline._step_kline(frame, config)
        breakout_index = 3  # checks[3] 為「收盤突破 MA5 且突破前一日最高價」
        self.assertEqual(step.index, 3)
        self.assertTrue(step.checks[breakout_index][1])

    def test_indicator_step_has_no_bollinger(self) -> None:
        """步驟 6 檢核 KD、MACD 與 RSI 過熱濾網，不得再出現布林通道。"""
        config = screener.TW_CONFIG
        frame = indicators.add_indicators(trend_frame(), ma_periods=config.ma_periods)
        step = pipeline._step_indicator(frame)
        labels = [label for label, _ in step.checks]
        self.assertEqual(len(step.checks), 3)
        self.assertTrue(any("KD" in label for label in labels))
        self.assertTrue(any("MACD" in label for label in labels))
        self.assertTrue(any("RSI" in label for label in labels))
        self.assertFalse(any("布林" in label for label in labels))

    def test_indicator_step_rsi_overbought_downgrades(self) -> None:
        """RSI ≥ 70 時，步驟 6 的 RSI 檢核必須不成立並降為警戒。"""
        data = pd.DataFrame(
            {
                "kd_k": [10.0, 50.0, 55.0],
                "kd_d": [12.0, 40.0, 45.0],
                "macd_hist": [0.1, 0.2, 0.3],
                "rsi": [50.0, 55.0, 80.0],
            }
        )
        step = pipeline._step_indicator(data)
        self.assertFalse(step.checks[2][1])
        self.assertEqual(step.status, pipeline.STATUS_WARN)

        data["rsi"] = [50.0, 55.0, 60.0]
        step_ok = pipeline._step_indicator(data)
        self.assertTrue(step_ok.checks[2][1])
        self.assertEqual(step_ok.status, pipeline.STATUS_PASS)

    def test_trend_step_ignores_unconfirmed_pivots(self) -> None:
        """步驟 1 只能採用 confirmed=True 的 pivot，未確認的轉折必須忽略。"""
        pivots = [
            {"type": "high", "position": 1, "price": 100.0, "confirmed": True},
            {"type": "low", "position": 2, "price": 90.0, "confirmed": True},
            {"type": "high", "position": 3, "price": 110.0, "confirmed": True},
            {"type": "low", "position": 4, "price": 95.0, "confirmed": True},
            # 未確認的頭（價格較低）：若被採用會讓「頭頭高」不成立
            {"type": "high", "position": 5, "price": 80.0, "confirmed": False},
        ]
        step = pipeline._step_trend(pivots)
        self.assertEqual(step.status, pipeline.STATUS_PASS)
        self.assertTrue(step.checks[0][1])
        self.assertTrue(step.checks[1][1])
        self.assertIn("已確認", step.detail)

    def test_position_step_uses_config_rise_limit(self) -> None:
        """步驟 2 的「距近 60 日低點漲幅」上限必須讀取 MarketConfig.max_rise_from_low。"""
        config = screener.US_CONFIG
        frame = indicators.add_indicators(trend_frame(), ma_periods=config.ma_periods)
        step = pipeline._step_position(frame, [], config)
        self.assertEqual(len(step.checks), 4)
        self.assertTrue(step.checks[3][1])
        self.assertIn(f"≤ {config.max_rise_from_low:.0%}", step.checks[3][0])

        strict = dataclasses.replace(config, max_rise_from_low=0.0)
        step_strict = pipeline._step_position(frame, [], strict)
        self.assertFalse(step_strict.checks[3][1])

    def test_evaluate_pipeline_returns_seven_steps(self) -> None:
        """完整檢核必須回傳 7 個步驟且不拋出例外。"""
        config = screener.TW_CONFIG
        frame = indicators.add_indicators(trend_frame(), ma_periods=config.ma_periods)
        result = pipeline.evaluate_pipeline(frame, config)
        self.assertEqual(len(result.steps), 7)
        self.assertIn(
            result.decision,
            (pipeline.DECISION_GO, pipeline.DECISION_WAIT, pipeline.DECISION_NO_GO),
        )
        self.assertEqual([step.index for step in result.steps], [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(len(result.as_rows()), 7)
        self.assertEqual(result.key_ma, config.support_ma)

    def test_evaluate_pipeline_handles_empty_frame(self) -> None:
        """空資料不得拋出例外，回傳 NO-GO。"""
        result = pipeline.evaluate_pipeline(pd.DataFrame(), screener.US_CONFIG)
        self.assertEqual(result.decision, pipeline.DECISION_NO_GO)
        self.assertEqual(len(result.steps), 7)

    def test_pipeline_stop_loss_uses_config_key_ma(self) -> None:
        """關鍵均線停損價必須等於設定的關鍵均線值。"""
        config = screener.TW_CONFIG
        frame = indicators.add_indicators(trend_frame(), ma_periods=config.ma_periods)
        result = pipeline.evaluate_pipeline(frame, config)
        self.assertAlmostEqual(
            result.stop_loss_ma,
            float(frame[f"ma{config.support_ma}"].iloc[-1]),
            places=6,
        )
        self.assertAlmostEqual(
            result.stop_loss_fixed,
            float(frame["close"].iloc[-1]) * (1.0 - pipeline.STOP_LOSS_PCT),
            places=6,
        )


class UsAdaptationTests(unittest.TestCase):
    """美股均線體系（5/10/20＋MA50＋MA200 年線濾網）的測試。"""

    def test_us_config_uses_zhujiahong_ma_system(self) -> None:
        """美股必須是 5/10/20 排列、MA50 關鍵均線、MA200 年線濾網、且開啟 7 步門檻。"""
        config = screener.US_CONFIG
        self.assertEqual(config.align_mas, (5, 10, 20))
        self.assertEqual(config.slope_mas, (20,))
        self.assertEqual(config.support_ma, 50)
        self.assertEqual(config.long_ma, 200)
        self.assertIn(200, config.ma_periods)
        self.assertTrue(config.long_ma_filter)
        self.assertTrue(config.pipeline_gate)

    def test_us_bull_alignment_includes_long_ma_filter(self) -> None:
        """美股多頭排列必須加上年線濾網條件。"""
        config = screener.US_CONFIG
        frame = indicators.add_indicators(
            trend_frame(wave_amp=0.3), ma_periods=config.ma_periods
        )
        triggers = screener.check_bull_alignment(frame, config)
        self.assertTrue(triggers, "合成多頭排列應成立")
        self.assertTrue(any("年線" in trigger for trigger in triggers))

    def test_us_bear_alignment_includes_long_ma_filter(self) -> None:
        """美股空頭排列必須加上年線濾網條件（反向）。"""
        config = screener.US_CONFIG
        frame = indicators.add_indicators(
            trend_frame(trend=-1.0, wave_amp=0.3), ma_periods=config.ma_periods
        )
        triggers = screener.check_bear_alignment(frame, config)
        self.assertTrue(triggers, "合成空頭排列應成立")
        self.assertTrue(any("年線" in trigger for trigger in triggers))


class PipelineGateTests(unittest.TestCase):
    """多方 7 步門檻（``passes_pipeline_gate``）的測試。"""

    @staticmethod
    def _result(decision: str) -> pipeline.PipelineResult:
        """建立只帶決策的檢核結果。"""
        return pipeline.PipelineResult(
            steps=(),
            decision=decision,
            score=80,
            stop_loss_fixed=1.0,
            stop_loss_ma=1.0,
            key_ma=20,
        )

    def test_bull_requires_go_or_wait(self) -> None:
        """多方分類僅接受 GO 與 等待。"""
        config = screener.TW_CONFIG
        self.assertTrue(
            screener.passes_pipeline_gate(
                screener.CATEGORY_BULL_ALIGN, self._result(pipeline.DECISION_GO), config
            )
        )
        self.assertTrue(
            screener.passes_pipeline_gate(
                screener.CATEGORY_PULLBACK_BUY, self._result(pipeline.DECISION_WAIT), config
            )
        )
        self.assertFalse(
            screener.passes_pipeline_gate(
                screener.CATEGORY_BOTTOM_RISE, self._result(pipeline.DECISION_NO_GO), config
            )
        )

    def test_bear_categories_are_not_gated(self) -> None:
        """空方分類不套用 7 步（該流程為做多流程）。"""
        config = screener.TW_CONFIG
        self.assertTrue(
            screener.passes_pipeline_gate(
                screener.CATEGORY_BEAR_ALIGN, self._result(pipeline.DECISION_NO_GO), config
            )
        )
        self.assertTrue(screener.passes_pipeline_gate(screener.CATEGORY_HIGH_BREAK_DOWN, None, config))

    def test_missing_result_blocks_bull(self) -> None:
        """檢核結果缺失時，多方訊號保守不輸出。"""
        self.assertFalse(screener.passes_pipeline_gate(screener.CATEGORY_BULL_ALIGN, None, screener.TW_CONFIG))

    def test_gate_can_be_disabled(self) -> None:
        """`pipeline_gate=False` 時不設 7 步門檻。"""
        config = dataclasses.replace(screener.TW_CONFIG, pipeline_gate=False)
        self.assertTrue(screener.passes_pipeline_gate(screener.CATEGORY_BULL_ALIGN, None, config))


class NotifierFormatTests(unittest.TestCase):
    """推播格式：多方多一行 7 步檢核，空方不顯示。"""

    def test_bull_signal_contains_pipeline_line(self) -> None:
        """多方訊號必須顯示「🎯 7 步檢核」。"""
        signal = screener.Signal(
            symbol="2330.TW",
            name="台積電",
            market=screener.MARKET_TW,
            category=screener.CATEGORY_BULL_ALIGN,
            close=100.0,
            change_pct=3.0,
            adx=30.0,
            vol_mult=1.8,
            triggers=["MA5>MA10>MA20"],
            tags=[],
            pipeline_decision=pipeline.DECISION_GO,
            pipeline_score=82,
        )
        text = notifier.format_signal(signal)
        self.assertIn("🎯 7 步檢核：GO（82/100）", text)

    def test_bear_signal_has_no_pipeline_line(self) -> None:
        """空方訊號不得出現 7 步檢核行。"""
        signal = screener.Signal(
            symbol="2317.TW",
            name="鴻海",
            market=screener.MARKET_TW,
            category=screener.CATEGORY_BEAR_ALIGN,
            close=100.0,
            change_pct=-3.0,
            adx=30.0,
            vol_mult=1.2,
            triggers=["MA5<MA10<MA20"],
            tags=[],
        )
        text = notifier.format_signal(signal)
        self.assertNotIn("7 步檢核", text)


if __name__ == "__main__":
    unittest.main()
