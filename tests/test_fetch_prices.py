import importlib.util
import json
import os
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("fetch_prices", ROOT / "scripts" / "fetch_prices.py")
fp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fp)

FAKE_PAYLOAD = {
    "search_metadata": {"google_flights_url": "https://example.invalid/flights"},
    "best_flights": [{
        "price": 9200, "total_duration": 215, "layovers": [],
        "flights": [{"airline": "範例航空", "flight_number": "XX 1",
                     "departure_airport": {"time": "2027-03-05 09:00"},
                     "arrival_airport": {"time": "2027-03-05 13:35"}}],
    }],
    "other_flights": [{
        "price": 8680, "total_duration": 260,
        "layovers": [{"duration": 60, "name": "X", "id": "XXX"}],
        "flights": [{"airline": "另一航空", "flight_number": "YY 2",
                     "departure_airport": {"time": "2027-03-05 08:00"},
                     "arrival_airport": {"time": "2027-03-05 14:20"}}],
    }],
}


class ParseTest(unittest.TestCase):
    def test_cheapest(self):
        r = fp.parse_cheapest(FAKE_PAYLOAD)
        self.assertEqual(r["price"], 8680)
        self.assertEqual(r["stops"], 1)
        self.assertEqual(r["airlines"], ["另一航空"])

    def test_no_results(self):
        self.assertIsNone(fp.parse_cheapest({"best_flights": [], "other_flights": []}))


class GuardTest(unittest.TestCase):
    def test_hard_cap(self):
        self.assertTrue(fp.guard_decision(186, 6, 230)[0])
        self.assertTrue(fp.guard_decision(224, 6, 230)[0])
        self.assertFalse(fp.guard_decision(225, 6, 230)[0])

    def test_unknown_usage_stops(self):
        self.assertFalse(fp.guard_decision(None, 6, 230)[0])

    def test_retry_kinds(self):
        self.assertTrue(fp.should_retry("network"))
        self.assertTrue(fp.should_retry("server"))
        for kind in ("auth", "quota", "no_results", "other"):
            self.assertFalse(fp.should_retry(kind))

    def test_expired(self):
        route = {"outbound_date": "2020-01-01"}
        self.assertTrue(fp.is_expired(route, date(2026, 12, 30)))
        route = {"outbound_date": "2027-03-05"}
        self.assertFalse(fp.is_expired(route, date(2026, 12, 30)))


class MainFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_path = Path(self.tmp.name) / "prices.json"
        self.orig_data = fp.DATA_PATH
        fp.DATA_PATH = self.data_path
        os.environ["SERPAPI_KEY"] = "fake-test-key"
        os.environ["TRIGGER"] = "manual"

    def tearDown(self):
        fp.DATA_PATH = self.orig_data
        self.tmp.cleanup()
        os.environ.pop("SERPAPI_KEY", None)

    def run_with(self, fake_http):
        orig = fp.http_get_json
        fp.http_get_json = fake_http
        try:
            return fp.main()
        finally:
            fp.http_get_json = orig

    def test_account_failure_stops_before_search(self):
        calls = []

        def fake(url, params, timeout=60):
            calls.append(url)
            raise fp.FetchError("網路錯誤", "network")

        self.assertEqual(self.run_with(fake), 1)
        self.assertEqual(calls, [fp.ACCOUNT_URL])  # no search attempted
        data = json.loads(self.data_path.read_text(encoding="utf-8"))
        self.assertEqual(data["status"], "account_check_failed")
        self.assertNotIn("fake-test-key", self.data_path.read_text(encoding="utf-8"))

    def test_quota_guard_stops(self):
        def fake(url, params, timeout=60):
            assert url == fp.ACCOUNT_URL
            return {"this_month_usage": 228, "searches_per_month": 250,
                    "plan_searches_left": 22, "plan_renewal_date": "2027-01-15"}

        self.assertEqual(self.run_with(fake), 0)
        data = json.loads(self.data_path.read_text(encoding="utf-8"))
        self.assertEqual(data["status"], "quota_hard_cap")

    def test_success_and_retry_once(self):
        state = {"searches": 0, "usage": 10}

        def fake(url, params, timeout=60):
            if url == fp.ACCOUNT_URL:
                return {"this_month_usage": state["usage"], "searches_per_month": 250,
                        "plan_searches_left": 250 - state["usage"],
                        "plan_renewal_date": "2027-01-15"}
            state["searches"] += 1
            state["usage"] += 1
            if state["searches"] == 1:
                raise fp.FetchError("網路錯誤", "network")  # retried once, then OK
            return FAKE_PAYLOAD

        self.assertEqual(self.run_with(fake), 0)
        data = json.loads(self.data_path.read_text(encoding="utf-8"))
        self.assertEqual(data["status"], "ok")
        # 6 planned searches + 1 retry attempt
        self.assertEqual(state["searches"], 7)
        self.assertEqual(data["counters"]["retry_searches"], 1)
        self.assertEqual(data["counters"]["manual_searches"], 7)
        route = data["routes"][0]
        self.assertEqual(route["best_price"], 8680)
        self.assertNotIn("fake-test-key", self.data_path.read_text(encoding="utf-8"))

    def test_auth_failure_not_retried(self):
        state = {"searches": 0}

        def fake(url, params, timeout=60):
            if url == fp.ACCOUNT_URL:
                return {"this_month_usage": 0, "searches_per_month": 250,
                        "plan_searches_left": 250, "plan_renewal_date": "2027-01-15"}
            state["searches"] += 1
            raise fp.FetchError("認證失敗（HTTP 401）", "auth")

        self.assertEqual(self.run_with(fake), 1)
        self.assertEqual(state["searches"], 6)  # each market once, zero retries


if __name__ == "__main__":
    unittest.main()
