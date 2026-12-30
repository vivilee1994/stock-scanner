"""screener 規則補強的單元測試（股價下限、美股條件、候選標籤、爆量突破）。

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

import screener  # noqa: E402


def flat_frame(**overrides: float) -> pd.DataFrame:
    """建立 230 根 K 棒、欄位為常數的合成 DataFrame（可覆寫任一欄位）。

    預設值會讓台股／美股都只觸發「多頭排列」一個分類（均線多排、站上 MA50/MA200、
    ADX > 20、流動性足夠），用來單獨驗證必備條件（例如股價下限）。

    Args:
        **overrides: 要覆寫的欄位與其常數值。

    Returns:
        含選股所需欄位的 DataFrame。
    """
    base: dict[str, float] = {
        "open": 19.8,
        "high": 20.5,
        "low": 19.5,
        "close": 20.0,
        "volume": 1_000_000.0,
        "ma5": 19.5,
        "ma10": 19.0,
        "ma20": 18.5,
        "ma50": 18.0,
        "ma60": 17.5,
        "ma200": 17.0,
        "slope_ma20": 0.5,
        "adx": 30.0,
        "turnover_ma20": 100_000_000.0,
        "change_pct": 1.0,
        "vol_mult": 1.0,
        "vol_ma20": 1_000_000.0,
    }
    base.update(overrides)
    data: dict[str, np.ndarray] = {
        key: np.full(230, value, dtype="float64") for key, value in base.items()
    }
    data["bb_width"] = np.full(230, np.nan)  # 讓布林收斂突破不成立
    return pd.DataFrame(data)


def scaled_flat_frame(close: float) -> pd.DataFrame:
    """建立等比例縮放價格後的 flat_frame（均線排列與量能條件維持不變）。

    用來單獨驗證「股價下限」：除了價格變低以外，其他條件（MA 多排、收盤站上
    MA20/MA50/MA200、ADX、流動性、量能倍數）都與 flat_frame 預設值相同。

    Args:
        close: 今日收盤價（縮放比例為 ``close / 20``）。

    Returns:
        含選股所需欄位的 DataFrame。
    """
    ratio = close / 20.0
    return flat_frame(
        open=19.8 * ratio,
        high=20.5 * ratio,
        low=19.5 * ratio,
        close=close,
        ma5=19.5 * ratio,
        ma10=19.0 * ratio,
        ma20=18.5 * ratio,
        ma50=18.0 * ratio,
        ma60=17.5 * ratio,
        ma200=17.0 * ratio,
    )


def us_pullback_frame(ma5: float) -> pd.DataFrame:
    """建立符合美股「回後買上漲」所有條件（僅 MA5 可調）的合成 DataFrame。

    Args:
        ma5: 最後一根 K 棒的 MA5 值（用來測試「收盤 > MA5」）。

    Returns:
        40 根 K 棒的 DataFrame。
    """
    n = 40
    lows = np.concatenate([np.full(15, 90.0), np.full(20, 95.0), np.full(5, 100.0)])
    highs = np.full(n, 100.0)
    highs[-2] = 105.0
    highs[-1] = 115.0
    close = np.full(n, 100.0)
    close[-1] = 110.0
    open_price = np.full(n, 100.0)
    open_price[-1] = 101.0
    volume = np.full(n, 1000.0)
    volume[-1] = 1300.0
    change_pct = np.zeros(n)
    change_pct[-1] = 3.0
    return pd.DataFrame(
        {
            "open": open_price,
            "high": highs,
            "low": lows,
            "close": close,
            "volume": volume,
            "ma5": np.full(n, ma5),
            "ma50": np.full(n, 95.0),
            "vol_ma20": np.full(n, 2000.0),
            "change_pct": change_pct,
        }
    )


def tag_frame(
    close: float,
    change_pct: float,
    vol_mult: float,
    prev_high: float,
    prev_low: float,
    volume_now: float = 1300.0,
    prev_volume: float = 1000.0,
) -> pd.DataFrame:
    """建立只給 build_tags 使用的最小 DataFrame（3 根 K 棒）。

    Args:
        close: 今日收盤價。
        change_pct: 今日漲跌幅（%）。
        vol_mult: 今日量能倍數（對 20 日均量）。
        prev_high: 前日最高價。
        prev_low: 前日最低價。
        volume_now: 今日成交量。
        prev_volume: 前日成交量。

    Returns:
        3 根 K 棒的 DataFrame（bb_width 為 NaN，布林收斂突破不成立）。
    """
    return pd.DataFrame(
        {
            "close": [100.0, 100.0, close],
            "change_pct": [0.0, 0.0, change_pct],
            "vol_mult": [1.0, 1.0, vol_mult],
            "high": [100.0, prev_high, 100.0],
            "low": [100.0, prev_low, 100.0],
            "volume": [prev_volume, prev_volume, volume_now],
            "bb_width": [np.nan, np.nan, np.nan],
        }
    )


class PriceFloorTests(unittest.TestCase):
    """必備條件「股價下限」的測試。"""

    def test_tw_price_floor_blocks_below_10(self) -> None:
        """台股收盤 ≤ 10 元不得輸出訊號；放寬 min_price 後同一資料就會有訊號。"""
        config = dataclasses.replace(screener.TW_CONFIG, pipeline_gate=False)
        self.assertTrue(screener.evaluate_signals("TEST", "測試", flat_frame(close=20.0), config))
        cheap = scaled_flat_frame(8.0)
        self.assertEqual(screener.evaluate_signals("TEST", "測試", cheap, config), [])
        relaxed = dataclasses.replace(config, min_price=0.0)
        self.assertTrue(screener.evaluate_signals("TEST", "測試", cheap, relaxed))

    def test_us_price_floor_blocks_below_5(self) -> None:
        """美股收盤 ≤ 5 美元不得輸出訊號；放寬 min_price 後同一資料就會有訊號。"""
        config = dataclasses.replace(screener.US_CONFIG, pipeline_gate=False)
        self.assertTrue(screener.evaluate_signals("TEST", "測試", flat_frame(close=20.0), config))
        cheap = scaled_flat_frame(4.0)
        self.assertEqual(screener.evaluate_signals("TEST", "測試", cheap, config), [])
        relaxed = dataclasses.replace(config, min_price=0.0)
        self.assertTrue(screener.evaluate_signals("TEST", "測試", cheap, relaxed))

    def test_config_thresholds(self) -> None:
        """MarketConfig 的股價下限與距低點漲幅上限必須符合規則書。"""
        self.assertEqual(screener.TW_CONFIG.min_price, 10.0)
        self.assertEqual(screener.US_CONFIG.min_price, 5.0)
        self.assertEqual(screener.TW_CONFIG.max_rise_from_low, 0.45)
        self.assertEqual(screener.US_CONFIG.max_rise_from_low, 0.50)


class UsConditionTests(unittest.TestCase):
    """美股補強條件的測試。"""

    def test_us_bottom_rise_requires_ma5_above_ma10(self) -> None:
        """美股低檔起漲必須符合 MA5 > MA10。"""

        def small(ma5: float) -> pd.DataFrame:
            """建立 6 根 K 棒的最小 DataFrame（MA20 走平轉上、站上 MA50、量增）。"""
            return pd.DataFrame(
                {
                    "close": np.full(6, 100.0),
                    "ma5": np.full(6, ma5),
                    "ma10": np.full(6, 99.5),
                    "ma20": np.full(6, 95.0),
                    "ma50": np.full(6, 90.0),
                    "slope_ma20": np.array([-0.5, -0.5, -0.2, 0.0, 0.1, 0.2]),
                    "vol_mult": np.full(6, 1.8),
                }
            )

        self.assertEqual(screener.check_bottom_rise(small(99.0), screener.US_CONFIG), [])
        triggers = screener.check_bottom_rise(small(101.0), screener.US_CONFIG)
        self.assertEqual(len(triggers), 4)
        self.assertTrue(any("MA5>MA10" in text for text in triggers))

    def test_us_pullback_requires_close_above_ma5(self) -> None:
        """美股回後買上漲必須符合「收盤 > MA5」。"""
        triggers = screener.check_pullback_buy(us_pullback_frame(108.0), screener.US_CONFIG)
        self.assertEqual(len(triggers), 6)
        self.assertTrue(any("MA5" in text for text in triggers))
        self.assertEqual(screener.check_pullback_buy(us_pullback_frame(111.0), screener.US_CONFIG), [])


class TagTests(unittest.TestCase):
    """候選標籤規則的測試。"""

    def test_volume_breakout_flag(self) -> None:
        """爆量突破＝漲幅 > 3% 且量 > 20 日均量 2 倍。"""
        cfg = screener.US_CONFIG
        self.assertTrue(screener.is_volume_breakout(flat_frame(change_pct=3.5, vol_mult=2.5), cfg))
        self.assertFalse(screener.is_volume_breakout(flat_frame(change_pct=3.5, vol_mult=1.9), cfg))
        self.assertFalse(screener.is_volume_breakout(flat_frame(change_pct=2.5, vol_mult=2.5), cfg))

    def test_next_day_tag_from_volume_breakout(self) -> None:
        """非回檔型分類也會因「爆量突破」取得隔日沖候選標籤。"""
        cfg = screener.TW_CONFIG
        tags = screener.build_tags(
            screener.CATEGORY_BULL_ALIGN,
            tag_frame(close=110.0, change_pct=3.5, vol_mult=2.5, prev_high=111.0, prev_low=99.0),
            cfg,
        )
        self.assertIn(screener.TAG_NEXT_DAY, tags)
        tags_quiet = screener.build_tags(
            screener.CATEGORY_BULL_ALIGN,
            tag_frame(close=110.0, change_pct=3.5, vol_mult=1.9, prev_high=111.0, prev_low=99.0),
            cfg,
        )
        self.assertNotIn(screener.TAG_NEXT_DAY, tags_quiet)

    def test_daytrade_long_requires_close_above_prev_high(self) -> None:
        """當沖候選（做多）必須「收盤 > 前日高」。"""
        cfg = screener.TW_CONFIG
        tags = screener.build_tags(
            screener.CATEGORY_BULL_ALIGN,
            tag_frame(close=110.0, change_pct=3.0, vol_mult=1.8, prev_high=105.0, prev_low=99.0),
            cfg,
        )
        self.assertIn(screener.TAG_DAYTRADE_LONG, tags)
        tags_no_break = screener.build_tags(
            screener.CATEGORY_BULL_ALIGN,
            tag_frame(close=110.0, change_pct=3.0, vol_mult=1.8, prev_high=115.0, prev_low=99.0),
            cfg,
        )
        self.assertNotIn(screener.TAG_DAYTRADE_LONG, tags_no_break)

    def test_daytrade_short_requires_close_below_prev_low(self) -> None:
        """當沖候選（做空）必須「收盤 < 前日低」。"""
        cfg = screener.TW_CONFIG
        tags = screener.build_tags(
            screener.CATEGORY_HIGH_BREAK_DOWN,
            tag_frame(close=95.0, change_pct=-3.0, vol_mult=1.8, prev_high=101.0, prev_low=100.0),
            cfg,
        )
        self.assertIn(screener.TAG_DAYTRADE_SHORT, tags)
        tags_held = screener.build_tags(
            screener.CATEGORY_HIGH_BREAK_DOWN,
            tag_frame(close=95.0, change_pct=-3.0, vol_mult=1.8, prev_high=101.0, prev_low=90.0),
            cfg,
        )
        self.assertNotIn(screener.TAG_DAYTRADE_SHORT, tags_held)


if __name__ == "__main__":
    unittest.main()
