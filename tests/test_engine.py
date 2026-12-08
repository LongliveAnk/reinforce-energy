import os
import tempfile
import unittest
from pathlib import Path
import http.client
import json
from unittest.mock import patch

from engine import ENERGY_LEVELS, MarketState, ModelConfig, atr_from_candles, best_level_ofi, breakout_estimate, energy_level, rvol_from_candles, trend_direction
from market_data import fetch_candles


class EngineTests(unittest.TestCase):
    def test_best_level_ofi_bid_and_ask_size_changes(self):
        previous = {"bid": 100.0, "bid_size": 5.0, "ask": 101.0, "ask_size": 4.0}
        current = {"bid": 100.0, "bid_size": 7.0, "ask": 101.0, "ask_size": 3.0}
        self.assertEqual(best_level_ofi(previous, current), 3.0)


    def test_best_level_ofi_quote_improvements(self):
        previous = {"bid": 100.0, "bid_size": 5.0, "ask": 102.0, "ask_size": 4.0}
        current = {"bid": 101.0, "bid_size": 3.0, "ask": 101.0, "ask_size": 2.0}
        self.assertEqual(best_level_ofi(previous, current), 1.0)


    def test_energy_tiers_are_configurable(self):
        thresholds = [20, 30, 40, 45, 55, 65, 75, 85, 95]
        config = ModelConfig(energy_thresholds=thresholds)
        self.assertEqual(len(ENERGY_LEVELS), 10)
        self.assertEqual([energy_level(x, config) for x in (19, 20, 45, 95)], [1.0, 1.236, 2.0, 4.618])

    def test_trend_direction_uses_price_ema_alignment_and_history(self):
        self.assertIsNone(trend_direction([100.0] * 54))
        self.assertEqual(trend_direction([100.0] * 60), "range")
        self.assertEqual(trend_direction([100.0 + i for i in range(60)]), "large_bull")
        self.assertEqual(trend_direction([160.0 - i for i in range(60)]), "large_bear")
        self.assertIn(trend_direction([100 + i * 0.02 + 1.0 * __import__("math").sin(i / 5) for i in range(120)]), {"chop_up", "chop_down"})

    def test_candle_history_refresh_merges_without_duplicates_or_reordering(self):
        with tempfile.TemporaryDirectory() as temp:
            os.environ["LOCALAPPDATA"] = temp
            state = MarketState("BTC-USDT-SWAP")
            candles = [[str(ts * 60_000), "100", "102", "99", str(100 + ts), "1", "1", "1", "1"] for ts in range(1, 4)]
            state.preload_candles(candles[::-1])
            state.preload_candles(candles[::-1])
            state.add_candle(candles[1])
            state.add_candle(candles[0])
            self.assertEqual([candle["ts"] for candle in state.candles], [60.0, 120.0, 180.0])
            self.assertEqual([candle["close"] for candle in state.candles], [101.0, 102.0, 103.0])

    def test_candle_fetch_retries_truncated_response(self):
        payload = json.dumps({"code": "0", "data": [["60000", "1", "2", "1", "2", "1", "1", "1", "1"]]}).encode()
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return None
            def read(self): return payload
        with patch("market_data.urllib.request.urlopen", side_effect=[http.client.IncompleteRead(b""), Response()]) as opener, patch("market_data.time.sleep"):
            candles = fetch_candles("BTC-USDT-SWAP", "4H")
        self.assertEqual(len(candles), 1)
        self.assertEqual(opener.call_count, 2)

    def test_candle_fetch_falls_back_to_history_endpoint_on_empty_data(self):
        empty = json.dumps({"code": "0", "data": []}).encode()
        good = json.dumps({"code": "0", "data": [["60000", "1", "2", "1", "2", "1", "1", "1", "1"]]}).encode()
        class Response:
            def __init__(self, body): self.body = body
            def __enter__(self): return self
            def __exit__(self, *args): return None
            def read(self): return self.body
        with patch("market_data.urllib.request.urlopen", side_effect=[Response(empty), Response(good)]) as opener:
            candles = fetch_candles("BTC-USDT-SWAP", "1D")
        self.assertEqual(len(candles), 1)
        self.assertIn("history-candles", opener.call_args_list[-1].args[0].full_url)


    def test_atr_rvol_require_real_history(self):
        self.assertIsNone(atr_from_candles([]))
        self.assertIsNone(rvol_from_candles([]))
        candles = [{"high": 12.0, "low": 10.0, "close": 11.0, "volume": 2.0} for _ in range(15)]
        self.assertEqual(atr_from_candles(candles, 14), 2.0)
        candles = [{"high": 12.0, "low": 10.0, "close": 11.0, "volume": 3.0} for _ in range(21)]
        candles[-1]["volume"] = 6.0
        self.assertEqual(rvol_from_candles(candles, 20), 2.0)

    def test_breakout_estimate_needs_sufficient_history_and_probabilities_sum(self):
        candles = []
        for i in range(120):
            width = 1.0 if i < 105 else 0.2
            candles.append({"ts": float(i), "open": 100.0, "high": 100.0 + width,
                            "low": 100.0 - width, "close": 100.0 + (0.01 * (i % 3)),
                            "volume": 30.0 if i == 119 else 10.0, "confirm": 1})
        self.assertIsNone(breakout_estimate(candles[:74]))
        result = breakout_estimate(candles)
        self.assertIsNotNone(result)
        self.assertEqual(result.contraction, "ǿ����")
        self.assertAlmostEqual(
            result.up_probability + result.down_probability + result.no_break_probability,
            100.0,
        )
        self.assertEqual(result.horizon_bars, 20)


    def test_disconnected_or_stale_market_does_not_score(self):
        with tempfile.TemporaryDirectory() as temp:
            os.environ["LOCALAPPDATA"] = temp
            state = MarketState("BTC-USDT-SWAP")
            state.connected = True
            state.add_book({"ts": "1000", "bids": [["100", "3"]], "asks": [["101", "4"]]}, received_at=100.0)
            first = state.snapshot(100.5)
            self.assertIsNotNone(first.long_score)
            self.assertIsNone(first.ofi)
            self.assertIsNone(first.cvd)
            self.assertIsNone(state.snapshot(104.0).long_score)
            state.connected = False
            metric = state.snapshot(101.0)
            self.assertFalse(metric.valid)
            self.assertIsNone(metric.price)
            self.assertIsNone(metric.long_score)


    def test_bad_crossed_book_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            os.environ["LOCALAPPDATA"] = temp
            state = MarketState("BTC-USDT-SWAP")
            with self.assertRaisesRegex(ValueError, "crossed"):
                state.add_book({"ts": "1000", "bids": [["101", "3"]], "asks": [["100", "4"]]}, received_at=100.0)


if __name__ == "__main__":
    unittest.main()
