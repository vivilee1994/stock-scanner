"""候選池（universe）與設定檔擴充的單元測試。

執行方式（不需網路、不需 API Key）::

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import screener  # noqa: E402
import universe  # noqa: E402


class ParseTests(unittest.TestCase):
    """解析公開清單的純函式測試。"""

    def test_parse_tw_listed_keeps_four_digit_codes(self) -> None:
        rows = [
            {"公司代號": "2330", "公司簡稱": "台積電"},
            {"公司代號": "0050", "公司簡稱": "元大台灣50"},
            {"公司代號": "2881A", "公司簡稱": "富邦金甲特"},
            {"公司代號": "6488", "公司簡稱": ""},
        ]
        parsed = universe.parse_tw_listed(rows)
        self.assertEqual(set(parsed), {"2330.TW", "0050.TW", "6488.TW"})
        self.assertEqual(parsed["2330.TW"], "台積電")
        self.assertEqual(parsed["6488.TW"], "6488")  # 沒有簡稱時退回代號

    def test_parse_tw_otc_uses_two_suffix(self) -> None:
        rows = [
            {"SecuritiesCompanyCode": "6488", "CompanyAbbreviation": "環球晶"},
            {"SecuritiesCompanyCode": "1240", "CompanyName": "茂生農經股份有限公司"},
            {"SecuritiesCompanyCode": "00411A", "CompanyAbbreviation": "主動統一前沿科技"},
        ]
        parsed = universe.parse_tw_otc(rows)
        self.assertEqual(parsed["6488.TWO"], "環球晶")
        self.assertEqual(parsed["1240.TWO"], "茂生農經股份有限公司")  # 簡稱空白時用全名
        self.assertNotIn("00411A.TWO", parsed)

    def test_parse_us_quotes_filters_non_equity(self) -> None:
        quotes = [
            {"symbol": "NVDA", "shortName": "NVIDIA Corporation", "quoteType": "EQUITY"},
            {"symbol": "SPY", "shortName": "SPDR S&P 500", "quoteType": "ETF"},
            {"symbol": "BTC-USD", "shortName": "Bitcoin", "quoteType": "CRYPTOCURRENCY"},
            {"symbol": "BRK-B", "quoteType": "EQUITY"},
            {"symbol": "bad symbol", "shortName": "x", "quoteType": "EQUITY"},
            {"symbol": "NVDA", "shortName": "重複", "quoteType": "EQUITY"},
        ]
        parsed = universe.parse_us_quotes(quotes)
        self.assertEqual(parsed["NVDA"], "NVIDIA Corporation")
        self.assertEqual(parsed["BRK-B"], "BRK-B")  # 沒有名稱時退回代號
        self.assertEqual(len(parsed), 2)


class CacheTests(unittest.TestCase):
    """候選池快取的讀寫與 TTL。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._patch = mock.patch.object(universe, "UNIVERSE_DIR", Path(self._tmp.name))
        self._patch.start()

    def tearDown(self) -> None:
        self._patch.stop()
        self._tmp.cleanup()

    def test_save_then_load_round_trip(self) -> None:
        self.assertTrue(universe.save_cache("tw", {"2330.TW": "台積電"}))
        self.assertEqual(universe.load_cache("tw"), {"2330.TW": "台積電"})

    def test_expired_cache_returns_none(self) -> None:
        universe.save_cache("us", {"AAPL": "蘋果"})
        self.assertIsNone(universe.load_cache("us", ttl_hours=0.0))

    def test_empty_items_are_not_written(self) -> None:
        self.assertFalse(universe.save_cache("tw", {}))
        self.assertIsNone(universe.load_cache("tw"))

    def test_cache_status_reports_count_and_update_time(self) -> None:
        self.assertIsNone(universe.cache_status("tw"))
        universe.save_cache("tw", {"2330.TW": "台積電", "6488.TWO": "環球晶"})
        status = universe.cache_status("tw")
        self.assertIsNotNone(status)
        assert status is not None
        self.assertEqual(status["count"], 2)
        self.assertFalse(status["stale"])
        self.assertRegex(status["updated"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
        stale = universe.cache_status("tw", ttl_hours=0.0)
        self.assertTrue(stale["stale"] if stale else False)


class FetchTests(unittest.TestCase):
    """抓取流程：快取優先、失敗時回傳空字典、合併多個來源。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._patch = mock.patch.object(universe, "UNIVERSE_DIR", Path(self._tmp.name))
        self._patch.start()

    def tearDown(self) -> None:
        self._patch.stop()
        self._tmp.cleanup()

    def test_us_universe_merges_screeners(self) -> None:
        first = {"quotes": [{"symbol": "NVDA", "shortName": "NVIDIA", "quoteType": "EQUITY"}]}
        second = {
            "quotes": [
                {"symbol": "NVDA", "shortName": "重複", "quoteType": "EQUITY"},
                {"symbol": "MRNA", "shortName": "Moderna", "quoteType": "EQUITY"},
            ]
        }
        with mock.patch.object(universe.yf, "screen", side_effect=[first, second]) as screen:
            items = universe.fetch_us_universe(("most_actives", "day_gainers"), use_cache=False)
        self.assertEqual(screen.call_count, 2)
        self.assertEqual(items, {"NVDA": "NVIDIA", "MRNA": "Moderna"})

    def test_us_universe_survives_screener_error(self) -> None:
        with mock.patch.object(universe.yf, "screen", side_effect=RuntimeError("boom")):
            self.assertEqual(universe.fetch_us_universe(("most_actives",), use_cache=False), {})

    def test_tw_universe_merges_listed_and_otc(self) -> None:
        listed = [{"公司代號": "2330", "公司簡稱": "台積電"}]
        otc = [{"SecuritiesCompanyCode": "6488", "CompanyAbbreviation": "環球晶"}]
        with mock.patch.object(universe, "_get_json", side_effect=[listed, otc]):
            items = universe.fetch_tw_universe(("listed", "otc"), use_cache=False)
        self.assertEqual(items, {"2330.TW": "台積電", "6488.TWO": "環球晶"})

    def test_tw_universe_returns_empty_when_endpoint_fails(self) -> None:
        with mock.patch.object(universe, "_get_json", return_value=None):
            self.assertEqual(universe.fetch_tw_universe(("listed", "otc"), use_cache=False), {})

    def test_second_call_uses_cache(self) -> None:
        listed = [{"公司代號": "2330", "公司簡稱": "台積電"}]
        with mock.patch.object(universe, "_get_json", return_value=listed) as getter:
            first = universe.fetch_tw_universe(("listed",))
            second = universe.fetch_tw_universe(("listed",))
        self.assertEqual(getter.call_count, 1)
        self.assertEqual(first, second)

    def test_get_universe_dispatches_by_market(self) -> None:
        with mock.patch.object(universe, "fetch_us_universe", return_value={"AAPL": "蘋果"}) as us:
            self.assertEqual(universe.get_universe("US", {"us_screen_count": 50}), {"AAPL": "蘋果"})
        self.assertEqual(us.call_args.args[1], 50)
        with mock.patch.object(universe, "fetch_tw_universe", return_value={}) as tw:
            universe.get_universe("TW", {"tw_markets": ["listed"]})
        self.assertEqual(tw.call_args.args[0], ("listed",))
        self.assertEqual(universe.get_universe("JP", {}), {})

    def test_get_universe_force_skips_cache(self) -> None:
        with mock.patch.object(
            universe, "fetch_tw_universe", return_value={"2330.TW": "台積電"}
        ) as tw:
            universe.get_universe("TW", {"tw_markets": ["listed"]})
            universe.get_universe("TW", {"tw_markets": ["listed"]}, force=True)
        self.assertEqual(
            [call.kwargs["use_cache"] for call in tw.call_args_list],
            [True, False],
        )


class ScanTargetTests(unittest.TestCase):
    """screener 的候選池設定與清單合併。"""

    def test_universe_config_defaults(self) -> None:
        config = screener.get_universe_config({})
        self.assertTrue(config["enabled"])
        self.assertEqual(config["top_n"], 20)
        self.assertEqual(config["tw_markets"], list(universe.TW_MARKETS))

    def test_universe_config_overrides_and_coerces(self) -> None:
        config = screener.get_universe_config(
            {
                "universe": {
                    "enabled": False,
                    "top_n": "5",
                    "us_screeners": ["day_gainers"],
                    "tw_markets": "listed,otc",
                }
            }
        )
        self.assertFalse(config["enabled"])
        self.assertEqual(config["top_n"], 5)
        self.assertEqual(config["us_screeners"], ["day_gainers"])
        self.assertEqual(config["tw_markets"], ["listed", "otc"])

    def test_resolve_scan_targets_merges_watchlist_first(self) -> None:
        settings = {"watchlist": {"tw": {"2330.TW": "台積電"}}, "universe": {"enabled": True}}
        with mock.patch.object(
            universe, "get_universe", return_value={"2330.TW": "重複", "6488.TWO": "環球晶"}
        ):
            tickers, names = screener.resolve_scan_targets(settings, "TW")
        self.assertEqual(tickers, ["2330.TW", "6488.TWO"])
        self.assertEqual(names["2330.TW"], "台積電")  # 自選股名稱優先
        self.assertEqual(names["6488.TWO"], "環球晶")

    def test_resolve_scan_targets_respects_switch_and_override(self) -> None:
        settings = {"watchlist": {"tw": {"2330.TW": "台積電"}}}
        with mock.patch.object(
            universe, "get_universe", return_value={"6488.TWO": "環球晶"}
        ) as getter:
            tickers, _ = screener.resolve_scan_targets(settings, "TW", use_universe=False)
            self.assertEqual(tickers, ["2330.TW"])
            override, _ = screener.resolve_scan_targets(settings, "TW", tickers_override="2317.TW")
            self.assertEqual(override, ["2317.TW"])
        getter.assert_not_called()

    def test_resolve_scan_targets_falls_back_on_error(self) -> None:
        settings = {"watchlist": {"tw": {"2330.TW": "台積電"}}}
        with mock.patch.object(universe, "get_universe", side_effect=RuntimeError("boom")):
            tickers, names = screener.resolve_scan_targets(settings, "TW")
        self.assertEqual(tickers, ["2330.TW"])
        self.assertEqual(names, {"2330.TW": "台積電"})

    def test_resolve_scan_targets_disabled_in_settings(self) -> None:
        settings = {"watchlist": {"tw": {"2330.TW": "台積電"}}, "universe": {"enabled": False}}
        with mock.patch.object(
            universe, "get_universe", return_value={"6488.TWO": "環球晶"}
        ) as getter:
            tickers, _ = screener.resolve_scan_targets(settings, "TW")
        self.assertEqual(tickers, ["2330.TW"])
        getter.assert_not_called()

    def test_merge_pool_keeps_watchlist_first_and_dedupes(self) -> None:
        tickers, names = screener.merge_pool(
            "TW",
            ["2330.TW"],
            {"2330.TW": "台積電"},
            {"2330.TW": "重複名稱", "6488.TWO": "環球晶", "  ": "空白代碼", "2317": ""},
        )
        self.assertEqual(tickers, ["2330.TW", "6488.TWO", "2317.TW"])
        self.assertEqual(names["2330.TW"], "台積電")  # 自選股名稱優先
        self.assertEqual(names["6488.TWO"], "環球晶")
        self.assertEqual(names["2317.TW"], "2317.TW")  # 名稱空白時退回代碼

    def test_limit_signals(self) -> None:
        signals = [
            screener.Signal(
                symbol=f"S{index}",
                name=f"股票{index}",
                market="TW",
                category="多頭排列",
                close=100.0,
                change_pct=1.0,
                adx=30.0,
                vol_mult=2.0,
                triggers=["條件"],
            )
            for index in range(5)
        ]
        self.assertEqual(len(screener.limit_signals(signals, 2)), 2)
        self.assertEqual(len(screener.limit_signals(signals, 0)), 5)
        self.assertEqual(len(screener.limit_signals(signals, -1)), 5)


def _taifex_row(code: str, name: str, *, futures: bool = True, listed: bool = False,
                otc: bool = False, listed_etf: bool = False) -> str:
    """組出期交所「股票期貨/股票選擇權 交易標的」表格的一列（欄位順序同官網）。"""
    def mark(text: str) -> str:
        if not text:
            return "<td></td>"
        return f'<td><font>●</font><span class="sr-only">{text}</span></td>'

    cells = [
        "<td>CA</td>",
        "<td>某某股份有限公司</td>",
        f'<td align="center">{code}</td>',
        f"<td>{name}</td>",
        mark("是股票期貨標的") if futures else "<td></td>",
        "<td></td>",
        "<td></td>",
        mark("是上市普通股標的證券") if listed else "<td></td>",
        mark("是上櫃普通股標的證券") if otc else "<td></td>",
        mark("是上市ETF標的證券") if listed_etf else "<td></td>",
        "<td></td>",
        "<td>2,000</td>",
        "<td>8:45~13:45</td>",
    ]
    return "<tr>" + "".join(cells) + "</tr>"


SAMPLE_TAIFEX_HTML = (
    "<table>"
    + _taifex_row("2330", "台積電", listed=True)
    + _taifex_row("6488", "環球晶", otc=True)
    + _taifex_row("0050", "元大台灣50ETF", listed_etf=True)
    + _taifex_row("2317", "鴻海", futures=False, listed=True)  # 只有選擇權、沒有期貨
    + _taifex_row("006208", "富邦台50", listed_etf=True)  # 6 碼 ETF 代號不納入
    + "</table>"
)


class StockFuturesTests(unittest.TestCase):
    """個股期貨標的清單（期交所）的解析、快取與標記測試。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._patch = mock.patch.object(universe, "UNIVERSE_DIR", Path(self._tmp.name))
        self._patch.start()

    def tearDown(self) -> None:
        self._patch.stop()
        self._tmp.cleanup()

    def test_parse_keeps_futures_underlyings_with_market_suffix(self) -> None:
        parsed = universe.parse_tw_stock_futures(SAMPLE_TAIFEX_HTML)
        self.assertEqual(
            parsed,
            {"2330.TW": "台積電", "6488.TWO": "環球晶", "0050.TW": "元大台灣50ETF"},
        )
        self.assertNotIn("2317.TW", parsed)  # 沒有股票期貨
        self.assertNotIn("006208.TW", parsed)  # 非 4 碼代號

    def test_parse_empty_or_garbage_returns_empty(self) -> None:
        self.assertEqual(universe.parse_tw_stock_futures(""), {})
        self.assertEqual(universe.parse_tw_stock_futures("<html>維護中</html>"), {})

    def test_load_uses_cache_after_first_download(self) -> None:
        response = mock.Mock()
        response.content = SAMPLE_TAIFEX_HTML.encode("utf-8")
        with mock.patch.object(universe.requests, "get", return_value=response) as getter:
            first = universe.load_tw_stock_futures()
            second = universe.load_tw_stock_futures()
        self.assertEqual(getter.call_count, 1)
        self.assertEqual(first, second)
        self.assertEqual(universe.load_cache("tw_futures"), first)

    def test_load_returns_empty_when_download_fails(self) -> None:
        with mock.patch.object(universe.requests, "get", side_effect=RuntimeError("boom")):
            self.assertEqual(universe.load_tw_stock_futures(), {})

    def test_load_falls_back_to_stale_cache(self) -> None:
        universe.save_cache("tw_futures", {"2330.TW": "台積電"})
        with mock.patch.object(universe.requests, "get", side_effect=RuntimeError("boom")):
            self.assertEqual(universe.load_tw_stock_futures(ttl_hours=0.0), {"2330.TW": "台積電"})

    def test_mark_stock_futures_only_marks_tw_signals(self) -> None:
        signals = [
            screener.Signal("2330.TW", "台積電", "TW", "多頭排列", 100.0, 1.0, 30.0, 2.0),
            screener.Signal("2317.TW", "鴻海", "TW", "多頭排列", 100.0, 1.0, 30.0, 2.0),
        ]
        with mock.patch.object(
            universe, "load_tw_stock_futures", return_value={"2330.TW": "台積電"}
        ):
            marked = screener.mark_stock_futures(signals, "TW")
        self.assertEqual(marked, 1)
        self.assertTrue(signals[0].has_futures)
        self.assertFalse(signals[1].has_futures)

    def test_mark_stock_futures_skips_us_and_failures(self) -> None:
        us_signal = screener.Signal("AAPL", "蘋果", "US", "多頭排列", 100.0, 1.0, 30.0, 2.0)
        with mock.patch.object(universe, "load_tw_stock_futures") as loader:
            self.assertEqual(screener.mark_stock_futures([us_signal], "US"), 0)
        self.assertEqual(loader.call_count, 0)
        self.assertFalse(us_signal.has_futures)

        tw_signal = screener.Signal("2330.TW", "台積電", "TW", "多頭排列", 100.0, 1.0, 30.0, 2.0)
        with mock.patch.object(
            universe, "load_tw_stock_futures", side_effect=RuntimeError("boom")
        ):
            self.assertEqual(screener.mark_stock_futures([tw_signal], "TW"), 0)
        self.assertFalse(tw_signal.has_futures)


if __name__ == "__main__":
    unittest.main()


