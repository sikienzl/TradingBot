"""Tests for scripts/fetch_research_signal.py"""

# Allow importing the script as a module without running main()
import argparse
import contextlib
import email.utils
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

SCRIPT_PATH = os.path.join(os.path.dirname(
    __file__), "..", "scripts", "fetch_research_signal.py")


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "fetch_research_signal", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestMapFng(unittest.TestCase):
    def setUp(self):
        self.mod = _load_module()

    def _entry(self, value, classification, timestamp="1746144000"):
        return {"value": str(value), "value_classification": classification, "timestamp": timestamp}

    def test_extreme_greed_maps_to_bull(self):
        result = self.mod._map_fng(self._entry(80, "Extreme Greed"))
        self.assertEqual(result["market_regime"], "bull")
        self.assertGreater(result["sentiment_score"], 0)
        self.assertEqual(result["normalized_features"]
                         ["research_regime_bull"], 1.0)
        self.assertEqual(result["normalized_features"]
                         ["research_regime_bear"], 0.0)

    def test_extreme_fear_maps_to_bear(self):
        result = self.mod._map_fng(self._entry(10, "Extreme Fear"))
        self.assertEqual(result["market_regime"], "bear")
        self.assertLess(result["sentiment_score"], 0)
        self.assertEqual(result["normalized_features"]
                         ["research_regime_bear"], 1.0)
        self.assertGreater(result["normalized_features"]
                           ["research_risk_score"], 0)

    def test_neutral_maps_to_sideways(self):
        result = self.mod._map_fng(self._entry(50, "Neutral"))
        self.assertEqual(result["market_regime"], "sideways")
        self.assertAlmostEqual(result["sentiment_score"], 0.0)
        self.assertAlmostEqual(result["confidence"], 0.0)

    def test_greed_maps_to_bull(self):
        result = self.mod._map_fng(self._entry(65, "Greed"))
        self.assertEqual(result["market_regime"], "bull")

    def test_fear_maps_to_bear(self):
        result = self.mod._map_fng(self._entry(30, "Fear"))
        self.assertEqual(result["market_regime"], "bear")

    def test_output_has_required_keys(self):
        result = self.mod._map_fng(self._entry(60, "Greed"))
        required = ["timestamp_utc", "sentiment_score", "confidence", "risk_score",
                    "market_regime", "citations", "normalized_features", "integration"]
        for key in required:
            self.assertIn(key, result)

    def test_normalized_feature_keys(self):
        result = self.mod._map_fng(self._entry(40, "Fear"))
        nf = result["normalized_features"]
        for key in ["research_sentiment_score", "research_confidence", "research_risk_score",
                    "research_regime_bull", "research_regime_bear", "research_regime_sideways"]:
            self.assertIn(key, nf)

    def test_sentiment_score_clamped(self):
        result = self.mod._map_fng(self._entry(0, "Extreme Fear"))
        self.assertGreaterEqual(
            result["normalized_features"]["research_sentiment_score"], -1.0)
        result2 = self.mod._map_fng(self._entry(100, "Extreme Greed"))
        self.assertLessEqual(
            result2["normalized_features"]["research_sentiment_score"], 1.0)

    def test_citation_contains_url(self):
        result = self.mod._map_fng(self._entry(55, "Greed"))
        self.assertTrue(len(result["citations"]) > 0)
        self.assertIn("alternative.me", result["citations"][0])


class TestFetchFng(unittest.TestCase):
    def setUp(self):
        self.mod = _load_module()

    def test_raises_on_empty_data(self):
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({"data": []}).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        with (
            patch("urllib.request.urlopen", return_value=mock_response),
            self.assertRaises(ValueError),
        ):
            self.mod._fetch_fng()

    def test_returns_first_entry(self):
        entry = {"value": "72", "value_classification": "Greed",
                 "timestamp": "1746144000"}
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(
            {"data": [entry]}).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=mock_response):
            result = self.mod._fetch_fng()
        self.assertEqual(result["value"], "72")


class TestFetchNews(unittest.TestCase):
    def setUp(self):
        self.mod = _load_module()

    def test_news_items_are_deduplicated_and_keep_publication_and_fetch_times(self):
        published = email.utils.format_datetime(datetime.now(UTC) - timedelta(minutes=3))
        xml = (
            "<rss><channel>"
            f"<item><title>ETF approved</title><link>https://news.test/a</link><pubDate>{published}</pubDate></item>"
            "<item><title>Undated bullish headline</title><link>https://news.test/undated</link></item>"
            "</channel></rss>"
        ).encode()

        def response_for(_request, timeout):
            response = MagicMock()
            response.read.return_value = xml
            response.__enter__ = lambda _self: response
            response.__exit__ = MagicMock(return_value=False)
            return response

        with patch("urllib.request.urlopen", side_effect=response_for):
            result = self.mod._fetch_news_signal(["https://feed.test/one", "https://feed.test/two"], 24, 10)

        self.assertEqual(len(result["news_items"]), 1)
        item = result["news_items"][0]
        self.assertEqual(item["link"], "https://news.test/a")
        self.assertIn("published_at", item)
        self.assertIn("fetched_at", item)
        self.assertIn("content_sha256", item)


class TestNewsItemStoreWiring(unittest.TestCase):
    """The fetcher must persist every scored item as an immutable record."""

    def setUp(self):
        self.mod = _load_module()

    def _run_fetch(self, tmp_path, argv):
        published = email.utils.format_datetime(datetime.now(UTC) - timedelta(minutes=3))
        xml = (
            "<rss><channel>"
            f"<item><title>ETF approved</title><link>https://news.test/a</link>"
            f"<pubDate>{published}</pubDate></item>"
            "</channel></rss>"
        ).encode()

        def response_for(_request, timeout):
            response = MagicMock()
            response.read.return_value = xml
            response.__enter__ = lambda _self: response
            response.__exit__ = MagicMock(return_value=False)
            return response

        argv = ["--providers", "news", "--output", str(tmp_path / "signal.json")] + argv
        with (
            patch("urllib.request.urlopen", side_effect=response_for),
            patch.object(sys, "argv", ["fetch_research_signal.py", *argv]),
            patch("builtins.print"),
        ):
            self.mod.main()
        return json.loads((tmp_path / "signal.json").read_text(encoding="utf-8"))

    def test_store_receives_one_record_per_scored_item(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            store = tmp_path / "news.jsonl"
            signal = self._run_fetch(tmp_path, ["--news-store", str(store)])

            lines = [line for line in store.read_text(encoding="utf-8").splitlines() if line]
            self.assertEqual(len(lines), 1)
            record = json.loads(lines[0])
            self.assertEqual(record["link"], "https://news.test/a")
            self.assertTrue(record["published_at"])
            self.assertTrue(record["fetched_at"])
            self.assertTrue(record["stored_at"])
            self.assertEqual(signal["integration"]["news_store_appended"], 1)
            self.assertEqual(signal["integration"]["news_store_path"], str(store))

    def test_rerunning_the_fetch_does_not_duplicate_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            store = tmp_path / "news.jsonl"
            self._run_fetch(tmp_path, ["--news-store", str(store)])
            signal = self._run_fetch(tmp_path, ["--news-store", str(store)])

            lines = [line for line in store.read_text(encoding="utf-8").splitlines() if line]
            self.assertEqual(len(lines), 1)
            self.assertEqual(signal["integration"]["news_store_appended"], 0)
            self.assertEqual(signal["integration"]["news_store_duplicates"], 1)

    def test_unwritable_store_does_not_fail_the_signal(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            blocker = tmp_path / "blocked"
            blocker.write_text("not a directory", encoding="utf-8")
            signal = self._run_fetch(
                tmp_path, ["--news-store", str(blocker / "news.jsonl")]
            )

            self.assertTrue(signal["news_items"])
            self.assertIn("news_store_error", signal["integration"])

    def test_store_can_be_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            signal = self._run_fetch(tmp_path, ["--news-store", "none"])

            self.assertNotIn("news_store_path", signal["integration"])
            self.assertEqual(list(tmp_path.iterdir()), [tmp_path / "signal.json"])

    def test_resolve_store_path_disables_on_placeholder_values(self):
        for value in ("", "none", "NONE", "off", "false"):
            self.assertEqual(self.mod._resolve_store_path(value), "")
        self.assertTrue(self.mod._resolve_store_path("data/news.jsonl").endswith(
            os.path.join("data", "news.jsonl")))
        self.assertEqual(self.mod._resolve_store_path("/tmp/news.jsonl"), "/tmp/news.jsonl")


class TestMainCollaborators(unittest.TestCase):
    """Pins the helpers that ``main`` was split into, one behaviour each."""

    def setUp(self):
        self.mod = _load_module()

    # -- argument parser -------------------------------------------------

    def _clean_env(self):
        """Removes every RESEARCH_* override so the built-in defaults apply."""
        removed = {key: os.environ.pop(key)
                   for key in list(os.environ) if key.startswith("RESEARCH_")}
        self.addCleanup(os.environ.update, removed)

    def test_arg_parser_defaults(self):
        self._clean_env()
        args = self.mod._build_arg_parser().parse_args([])
        self.assertEqual(args.output, "data/research_signal_latest.json")
        self.assertEqual(args.providers, "fng")
        self.assertEqual(args.news_lookback_hours, 24)
        self.assertEqual(args.news_max_items_per_feed, 30)
        self.assertEqual(args.fng_weight, 1.0)
        self.assertEqual(args.news_weight, 0.6)

    def test_arg_parser_reads_environment_defaults(self):
        env = {
            "RESEARCH_PROVIDERS": "fng,news",
            "RESEARCH_NEWS_FEEDS": "https://one.example/rss",
            "RESEARCH_NEWS_LOOKBACK_HOURS": "6",
            "RESEARCH_NEWS_MAX_ITEMS_PER_FEED": "5",
            "RESEARCH_NEWS_STORE_PATH": "data/custom_news.jsonl",
            "RESEARCH_FNG_WEIGHT": "0.2",
            "RESEARCH_NEWS_WEIGHT": "0.8",
        }
        with patch.dict(os.environ, env, clear=False):
            args = self.mod._build_arg_parser().parse_args([])
        self.assertEqual(args.providers, "fng,news")
        self.assertEqual(args.news_feeds, "https://one.example/rss")
        self.assertEqual(args.news_lookback_hours, 6)
        self.assertEqual(args.news_max_items_per_feed, 5)
        self.assertEqual(args.news_store, "data/custom_news.jsonl")
        self.assertEqual(args.fng_weight, 0.2)
        self.assertEqual(args.news_weight, 0.8)

    def test_arg_parser_defaults_news_feeds_to_the_builtin_list(self):
        self._clean_env()
        args = self.mod._build_arg_parser().parse_args([])
        self.assertEqual(args.news_feeds, ",".join(self.mod.DEFAULT_NEWS_FEEDS))

    # -- provider / feed resolution --------------------------------------

    def test_resolve_providers_normalises_case_and_whitespace(self):
        self.assertEqual(
            self.mod._resolve_providers(" FNG , News,, "), ["fng", "news"])

    def test_resolve_providers_exits_when_nothing_is_configured(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), \
                self.assertRaises(SystemExit) as caught:
            self.mod._resolve_providers(" , ")
        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(
            stderr.getvalue().strip(),
            "ERROR: No providers configured. Use --providers fng,news")

    def test_resolve_news_feeds_falls_back_to_the_defaults(self):
        self.assertEqual(self.mod._resolve_news_feeds(" ,, "),
                         self.mod.DEFAULT_NEWS_FEEDS)
        self.assertEqual(self.mod._resolve_news_feeds(" https://a , https://b "),
                         ["https://a", "https://b"])

    # -- provider collection ---------------------------------------------

    def _args(self, **overrides):
        values = {"news_lookback_hours": 24, "news_max_items_per_feed": 30}
        values.update(overrides)
        return argparse.Namespace(**values)

    def test_collect_provider_signals_returns_signals_in_provider_order(self):
        fng = {"provider": "fng", "sentiment_score": 0.5}
        news = {"provider": "news", "sentiment_score": -0.5}
        with patch.object(self.mod, "_fetch_fng_signal", return_value=fng), \
                patch.object(self.mod, "_fetch_news_signal", return_value=news) as news_mock:
            signals, errors = self.mod._collect_provider_signals(
                ["fng", "news"], ["https://feed.example"], self._args())
        self.assertEqual(signals, [fng, news])
        self.assertEqual(errors, {})
        kwargs = news_mock.call_args.kwargs
        self.assertEqual(kwargs["feeds"], ["https://feed.example"])
        self.assertEqual(kwargs["lookback_hours"], 24)
        self.assertEqual(kwargs["max_items_per_feed"], 30)

    def test_collect_provider_signals_clamps_news_bounds(self):
        with patch.object(self.mod, "_fetch_fng_signal"), \
                patch.object(self.mod, "_fetch_news_signal", return_value={}) as news_mock:
            self.mod._collect_provider_signals(
                ["news"], [], self._args(news_lookback_hours=0,
                                         news_max_items_per_feed=-3))
        kwargs = news_mock.call_args.kwargs
        self.assertEqual(kwargs["lookback_hours"], 1)
        self.assertEqual(kwargs["max_items_per_feed"], 1)

    def test_collect_provider_signals_records_unknown_provider(self):
        signals, errors = self.mod._collect_provider_signals(
            ["telegram"], [], self._args())
        self.assertEqual(signals, [])
        self.assertEqual(errors, {"telegram": "unknown_provider"})

    def test_collect_provider_signals_error_taxonomy(self):
        cases = [
            (urllib.error.URLError("down"), "network_error: "),
            (ValueError("bad value"), "parse_error: "),
            (KeyError("missing"), "parse_error: "),
            (json.JSONDecodeError("bad", "doc", 0), "parse_error: "),
            (ET.ParseError("torn"), "parse_error: "),
        ]
        for exc, prefix in cases:
            with self.subTest(exc=type(exc).__name__):
                with patch.object(self.mod, "_fetch_fng_signal", side_effect=exc):
                    signals, errors = self.mod._collect_provider_signals(
                        ["fng"], [], self._args())
                self.assertEqual(signals, [])
                self.assertTrue(errors["fng"].startswith(prefix), errors["fng"])

    def test_collect_provider_signals_lets_unexpected_errors_escape(self):
        with patch.object(self.mod, "_fetch_fng_signal",
                          side_effect=RuntimeError("boom")), \
                self.assertRaises(RuntimeError):
            self.mod._collect_provider_signals(["fng"], [], self._args())

    def test_print_provider_failures_lists_every_reason(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.mod._print_provider_failures(
                {"fng": "network_error: down", "news": "unknown_provider"})
        self.assertEqual(
            stderr.getvalue().splitlines(),
            ["ERROR: All configured providers failed",
             "  - fng: network_error: down",
             "  - news: unknown_provider"])

    # -- output writing and console summary ------------------------------

    def test_write_signal_file_writes_indented_json_with_newline(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "signal.json"
            self.mod._write_signal_file(str(path), {"sentiment_score": 0.25})
            text = path.read_text(encoding="utf-8")
        self.assertTrue(text.endswith("}\n"))
        self.assertIn('\n  "sentiment_score": 0.25', text)
        self.assertEqual(json.loads(text), {"sentiment_score": 0.25})

    def test_store_summary_reports_disabled_store(self):
        self.assertEqual(self.mod._store_summary("", {}), "store=disabled")

    def test_store_summary_reports_records_and_appends(self):
        signal = {
            "integration": {
                "news_store": {"records": 12},
                "news_store_appended": 3,
            }
        }
        self.assertEqual(
            self.mod._store_summary("/var/news.jsonl", signal),
            "store=/var/news.jsonl (records=12, appended=3)")

    def test_store_summary_falls_back_to_unknown(self):
        self.assertEqual(
            self.mod._store_summary("/var/news.jsonl", {}),
            "store=/var/news.jsonl (records=unknown, appended=unknown)")

    def test_print_signal_summary_reports_headline_values(self):
        stdout = io.StringIO()
        signal = {"market_regime": "bull", "sentiment_score": 0.4,
                  "confidence": 0.8}
        with contextlib.redirect_stdout(stdout):
            self.mod._print_signal_summary(
                "/tmp/signal.json",
                [{"provider": "fng"}, {"provider": "news"}, {}],
                signal,
                "store=disabled",
            )
        self.assertEqual(
            stdout.getvalue().strip(),
            "Research signal written to /tmp/signal.json "
            "(providers=fng,news,?, regime=bull, sentiment=0.4, "
            "confidence=0.8, store=disabled)")


if __name__ == "__main__":
    unittest.main()
