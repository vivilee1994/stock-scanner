"""精簡版推播（分類分區、一檔一行）與 push 設定的單元測試。

執行方式（不需網路、不需 API Key）::

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import notifier  # noqa: E402
import screener  # noqa: E402


def make_signal(category: str, symbol: str, *, score: int = 0, adx: float = 20.0,
                change_pct: float = 1.0, decision: str = "",
                tags: tuple[str, ...] = (), has_futures: bool = False) -> screener.Signal:
    """建立測試用 Signal。"""
    return screener.Signal(
        symbol=symbol,
        name=symbol,
        market=screener.MARKET_TW,
        category=category,
        close=100.0,
        change_pct=change_pct,
        adx=adx,
        vol_mult=1.5,
        triggers=["X"],
        tags=list(tags),
        pipeline_decision=decision,
        pipeline_score=score,
        has_futures=has_futures,
    )


class CompactLineTests(unittest.TestCase):
    """單行格式的測試。"""

    def test_bull_line_has_score_without_price_or_adx(self) -> None:
        signal = make_signal(screener.CATEGORY_BULL_ALIGN, "2330.TW", score=82, adx=31.4,
                             change_pct=3.25, decision="GO")
        text = notifier.format_signal_compact(signal, 1)
        self.assertEqual(text, "1. 2330.TW 2330.TW 🎯GO 82")
        self.assertNotIn("觸發", text)
        self.assertNotIn("100.00", text)
        self.assertNotIn("%", text)
        self.assertNotIn("ADX", text)

    def test_bear_line_has_no_score(self) -> None:
        signal = make_signal(screener.CATEGORY_BEAR_ALIGN, "2317.TW", adx=26.7, change_pct=-1.08)
        text = notifier.format_signal_compact(signal, 2)
        self.assertEqual(text, "2. 2317.TW 2317.TW")


class SortForPushTests(unittest.TestCase):
    """分類內排序的測試（多方看分數、空方看 ADX）。"""

    def test_bull_sorted_by_score_then_change(self) -> None:
        low = make_signal(screener.CATEGORY_BULL_ALIGN, "AAA", score=70, change_pct=9.0, decision="等待")
        high = make_signal(screener.CATEGORY_BULL_ALIGN, "BBB", score=95, change_pct=2.0, decision="等待")
        tie_big = make_signal(screener.CATEGORY_BULL_ALIGN, "CCC", score=95, change_pct=7.0, decision="等待")
        ordered = notifier.sort_for_push([low, high, tie_big])
        self.assertEqual([s.symbol for s in ordered], ["CCC", "BBB", "AAA"])

    def test_bear_sorted_by_adx(self) -> None:
        weak = make_signal(screener.CATEGORY_BEAR_ALIGN, "AAA", adx=21.0)
        strong = make_signal(screener.CATEGORY_BEAR_ALIGN, "BBB", adx=51.2)
        ordered = notifier.sort_for_push([weak, strong])
        self.assertEqual([s.symbol for s in ordered], ["BBB", "AAA"])


class CompactMessageTests(unittest.TestCase):
    """分類分區訊息的測試。"""

    def _signals(self) -> list[screener.Signal]:
        return [
            make_signal(screener.CATEGORY_BULL_ALIGN, "B1", score=80, change_pct=5.0, decision="GO"),
            make_signal(screener.CATEGORY_BULL_ALIGN, "B2", score=95, change_pct=1.0, decision="等待"),
            make_signal(screener.CATEGORY_BULL_ALIGN, "B3", score=60, change_pct=9.0, decision="等待"),
            make_signal(screener.CATEGORY_BEAR_ALIGN, "R1", adx=30.0),
            make_signal(screener.CATEGORY_BEAR_ALIGN, "R2", adx=45.0),
        ]

    def test_groups_each_category_into_its_own_block(self) -> None:
        text = notifier.format_signals_compact(self._signals(), "TW", "2026-12-30", per_category=2)
        self.assertTrue(text.startswith("📊 TW stock screener｜2026-12-30\n符合 5 檔（多方 3｜空方 2）"))
        self.assertIn("每類最多列 2 筆", text)
        self.assertIn("🟢 多頭排列（3 檔，列前 2）\n1. B2", text)
        self.assertIn("🔴 空頭排列（2 檔）\n1. R2", text)
        self.assertNotIn("低檔起漲", text)  # 沒有訊號的分類預設不列
        self.assertLess(text.index("多頭排列"), text.index("空頭排列"))

    def test_per_category_zero_lists_everything(self) -> None:
        text = notifier.format_signals_compact(self._signals(), "TW", "2026-12-30", per_category=0)
        self.assertNotIn("每類最多列", text)
        self.assertIn("B3", text)
        self.assertIn("3. B3", text)

    def test_show_empty_lists_missing_categories(self) -> None:
        text = notifier.format_signals_compact(
            self._signals(), "TW", "2026-12-30", per_category=2, show_empty=True
        )
        self.assertIn("・低檔起漲（0 檔）", text)

    def test_empty_signals(self) -> None:
        text = notifier.format_signals_compact([], "US", "2026-12-30")
        self.assertEqual(text, "📊 US stock screener｜2026-12-30\n今日無符合條件的個股。")

    def test_format_signals_dispatches_by_style(self) -> None:
        compact = notifier.format_signals(self._signals(), "TW", "2026-12-30", style="compact")
        full = notifier.format_signals(self._signals(), "TW", "2026-12-30", style="full")
        self.assertIn("🟢 多頭排列", compact)
        self.assertNotIn("觸發", compact)
        self.assertIn("觸發：", full)
        self.assertNotIn("🟢 多頭排列", full)


class PushConfigTests(unittest.TestCase):
    """settings.yaml 的 push 區塊正規化測試。"""

    def test_defaults_when_section_missing(self) -> None:
        config = screener.get_push_config({})
        self.assertEqual(config["style"], "compact")
        self.assertEqual(config["per_category"], notifier.DEFAULT_PER_CATEGORY)
        self.assertFalse(config["show_empty"])
        self.assertTrue(config["show_tags"])
        self.assertTrue(config["show_futures"])

    def test_invalid_style_falls_back_to_default(self) -> None:
        config = screener.get_push_config({"push": {"style": "weird", "per_category": "x"}})
        self.assertEqual(config["style"], "compact")
        self.assertEqual(config["per_category"], notifier.DEFAULT_PER_CATEGORY)

    def test_reads_configured_values(self) -> None:
        config = screener.get_push_config(
            {"push": {"style": "FULL", "per_category": 3, "show_empty": True, "show_tags": False,
                      "show_futures": False}}
        )
        self.assertEqual(config["style"], "full")
        self.assertEqual(config["per_category"], 3)
        self.assertTrue(config["show_empty"])
        self.assertFalse(config["show_tags"])
        self.assertFalse(config["show_futures"])


class TagSectionTests(unittest.TestCase):
    """候選標籤獨立分區的測試（隔日沖候選／當沖候選各自一區）。"""

    def _signals(self) -> list[screener.Signal]:
        return [
            make_signal(screener.CATEGORY_BULL_ALIGN, "D1", score=80, decision="GO",
                        tags=(screener.TAG_DAYTRADE_LONG,)),
            make_signal(screener.CATEGORY_BULL_ALIGN, "D2", score=90, decision="等待",
                        tags=(screener.TAG_DAYTRADE_LONG,)),
            make_signal(screener.CATEGORY_PULLBACK_BUY, "N1", adx=25.0,
                        tags=(screener.TAG_NEXT_DAY,)),
            make_signal(screener.CATEGORY_MONTHLY_PRESSURE, "S1", adx=33.0, change_pct=-3.0,
                        tags=(screener.TAG_DAYTRADE_SHORT,)),
        ]

    def test_each_tag_gets_its_own_block_with_category_label(self) -> None:
        text = notifier.format_signals_compact(self._signals(), "TW", "2026-12-30", per_category=5)
        self.assertIn("⚡ 隔日沖候選（1 檔）\n1. 【回後買上漲】N1 N1", text)
        self.assertIn("⚡ 當沖候選（做多）（2 檔）\n1. 【多頭排列】D2", text)
        self.assertIn("⚡ 當沖候選（做空）（1 檔）\n1. 【月線壓力】S1", text)
        # 標籤區塊排在所有分類區塊之後，且順序固定
        self.assertLess(text.index("🔴 月線壓力"), text.index("⚡ 隔日沖候選"))
        self.assertLess(text.index("⚡ 隔日沖候選"), text.index("⚡ 當沖候選（做多）"))
        self.assertLess(text.index("⚡ 當沖候選（做多）"), text.index("⚡ 當沖候選（做空）"))

    def test_tag_blocks_are_capped_by_per_category(self) -> None:
        text = notifier.format_signals_compact(self._signals(), "TW", "2026-12-30", per_category=1)
        self.assertIn("⚡ 當沖候選（做多）（2 檔，列前 1）\n1. 【多頭排列】D2", text)
        self.assertNotIn("2. 【多頭排列】D1", text)

    def test_show_tags_false_hides_tag_blocks(self) -> None:
        text = notifier.format_signals_compact(
            self._signals(), "TW", "2026-12-30", per_category=5, show_tags=False
        )
        self.assertNotIn("⚡", text)
        self.assertNotIn("當沖候選", text)

    def test_no_tag_blocks_when_signals_have_no_tags(self) -> None:
        signals = [make_signal(screener.CATEGORY_BEAR_ALIGN, "R1", adx=30.0)]
        text = notifier.format_signals_compact(signals, "TW", "2026-12-30", per_category=5)
        self.assertNotIn("⚡", text)

    def test_unknown_tag_is_appended_after_known_tags(self) -> None:
        signals = [make_signal(screener.CATEGORY_BULL_ALIGN, "D1", score=80, decision="GO",
                               tags=("新標籤", screener.TAG_DAYTRADE_LONG))]
        text = notifier.format_signals_compact(signals, "TW", "2026-12-30", per_category=5)
        self.assertLess(text.index("⚡ 當沖候選（做多）"), text.index("⚡ 新標籤（1 檔）"))


class FuturesMarkTests(unittest.TestCase):
    """個股期貨標記與獨立區塊的測試。"""

    def _signals(self) -> list[screener.Signal]:
        return [
            make_signal(screener.CATEGORY_BULL_ALIGN, "F1", score=95, decision="等待",
                        has_futures=True),
            make_signal(screener.CATEGORY_BULL_ALIGN, "F2", score=80, decision="GO",
                        has_futures=True),
            make_signal(screener.CATEGORY_BULL_ALIGN, "N1", score=70, decision="等待"),
            make_signal(screener.CATEGORY_BEAR_ALIGN, "R1", adx=45.0, has_futures=True),
        ]

    def test_compact_line_appends_futures_mark(self) -> None:
        signal = make_signal(screener.CATEGORY_BULL_ALIGN, "2330.TW", score=82, decision="GO",
                             has_futures=True)
        self.assertTrue(notifier.format_signal_compact(signal, 1).endswith(" 📜期貨"))
        plain = make_signal(screener.CATEGORY_BULL_ALIGN, "2330.TW", score=82, decision="GO")
        self.assertNotIn("📜", notifier.format_signal_compact(plain, 1))

    def test_full_block_has_futures_line(self) -> None:
        signal = make_signal(screener.CATEGORY_BULL_ALIGN, "2330.TW", has_futures=True)
        self.assertIn("📜期貨：有（期交所股票期貨標的）", notifier.format_signal(signal))
        plain = make_signal(screener.CATEGORY_BULL_ALIGN, "2330.TW")
        self.assertNotIn("期貨", notifier.format_signal(plain))

    def test_futures_block_lists_and_caps(self) -> None:
        text = notifier.format_signals_compact(self._signals(), "TW", "2026-12-30", per_category=1)
        self.assertIn("📜期貨 有個股期貨（3 檔，列前 1）\n1. 【多頭排列】F1", text)
        self.assertNotIn("2. 【多頭排列】F2", text)
        # 區塊排在分類區塊之後
        self.assertLess(text.index("🔴 空頭排列"), text.index("📜期貨 有個股期貨"))
        # 分類區塊內每行仍看得到標記
        self.assertIn("1. F1 F1 🎯等待 95 📜期貨", text)
        full = notifier.format_signals_compact(self._signals(), "TW", "2026-12-30", per_category=5)
        self.assertIn("3. N1 N1 🎯等待 70\n", full)  # 沒有期貨的行沒有標記

    def test_show_futures_false_hides_block(self) -> None:
        text = notifier.format_signals_compact(
            self._signals(), "TW", "2026-12-30", per_category=5, show_futures=False
        )
        self.assertNotIn("有個股期貨", text)
        self.assertIn("📜期貨", text)  # 行尾標記仍保留

    def test_no_futures_block_when_no_signal_has_futures(self) -> None:
        signals = [make_signal(screener.CATEGORY_BULL_ALIGN, "N1", score=70, decision="等待")]
        text = notifier.format_signals_compact(signals, "TW", "2026-12-30", per_category=5)
        self.assertNotIn("個股期貨", text)


class MultiChatTests(unittest.TestCase):
    """多聊天室（TELEGRAM_CHAT_ID 逗號分隔）的測試。"""

    @staticmethod
    def _response(ok: bool = True) -> mock.Mock:
        response = mock.Mock()
        response.status_code = 200
        response.json.return_value = {"ok": ok}
        response.text = ""
        return response

    def test_parse_chat_ids_splits_and_dedupes(self) -> None:
        self.assertEqual(
            notifier.parse_chat_ids("1027000000, -1001234567890"),
            ["1027000000", "-1001234567890"],
        )
        self.assertEqual(notifier.parse_chat_ids("1027;-1001，1027"), ["1027", "-1001"])
        self.assertEqual(notifier.parse_chat_ids(""), [])
        self.assertEqual(notifier.parse_chat_ids(None), [])

    def test_mask_chat_id(self) -> None:
        self.assertEqual(notifier.mask_chat_id("-1001234567890"), "-100…890")
        self.assertEqual(notifier.mask_chat_id("12345"), "12345")

    def test_send_text_sends_to_every_chat_id(self) -> None:
        with mock.patch.object(notifier.requests, "post", return_value=self._response()) as post:
            with mock.patch.object(notifier.time, "sleep"):
                with mock.patch.dict(
                    "os.environ", {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "111,-222"}
                ):
                    ok = notifier.send_text("hi")
        self.assertTrue(ok)
        targets = [call.kwargs["json"]["chat_id"] for call in post.call_args_list]
        self.assertEqual(targets, ["111", "-222"])

    def test_one_failed_chat_still_sends_to_others(self) -> None:
        responses = [self._response(ok=False), self._response(ok=True)]
        with mock.patch.object(notifier.requests, "post", side_effect=responses) as post:
            with mock.patch.object(notifier.time, "sleep"):
                ok = notifier.send_text("hi", token="t", chat_id="111,-222", retries=0)
        self.assertFalse(ok)
        targets = [call.kwargs["json"]["chat_id"] for call in post.call_args_list]
        self.assertEqual(targets, ["111", "-222"])

    def test_missing_chat_id_returns_false(self) -> None:
        with mock.patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": ""}):
            self.assertFalse(notifier.send_text("hi"))


if __name__ == "__main__":
    unittest.main()
