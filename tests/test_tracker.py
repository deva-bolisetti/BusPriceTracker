import json
import sys
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import requests

import redbus_client
import tracker_direct


CONFIG = {"source": "Tuni", "destination": "Hyderabad", "date": "2026-12-07",
          "seat_type": "Any", "bus_ac_type": "Any", "min_drop_amount": 50}


def bus(prices, service_id="17"):
    return {
        "travelsName": "Sarayu Travels", "busType": "A/C Seater / Sleeper (2+1)",
        "departureTime": "2026-12-07 23:45:00", "serviceId": service_id,
        "isAc": True, "fareList": list(prices.values()),
        "fareDetailsBySeatType": {tier: [{"originalPrice": price, "count": 2}]
                                  for tier, price in prices.items()},
    }


class TrackingTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.config = root / "config.json"
        self.history = root / "history.json"
        self.summary = root / "summary.md"
        self.config.write_text(json.dumps(CONFIG), encoding="utf-8")

    def record_history(self, snapshot):
        original = json.dumps(snapshot)
        self.history.write_text(original, encoding="utf-8")
        return original

    def run_direct(self, inventory):
        with patch.multiple(tracker_direct, CONFIG_FILE=self.config, HISTORY_FILE=self.history,
                            NTFY_TOPIC="test-topic"), \
                patch.object(tracker_direct, "fetch_latest_buses", return_value=inventory), \
                patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": str(self.summary)}, clear=True):
            return tracker_direct.main()

    def test_missing_seat_tiers_fails_and_preserves_working_baseline(self):
        original = self.record_history({
            "signature": tracker_direct.search_signature_for(CONFIG),
            "buses": [bus({"SEATER": 900})],
        })
        current = bus({})
        current["fareList"] = [500, 900]
        with self.assertRaisesRegex(redbus_client.RedbusError, "seat-tier fares"):
            self.run_direct([current])
        self.assertEqual(self.history.read_text(encoding="utf-8"), original)
        self.assertIn("Missing seat-tier fares", self.summary.read_text(encoding="utf-8"))

    def test_any_and_single_sleeper_match_tiers_independently(self):
        previous = [bus({"SEATER": 700, "SLEEPER": 1000, "SINGLE_SLEEPER": 1200})]
        current = [bus({"SEATER": 650, "SLEEPER": 920, "SINGLE_SLEEPER": 1100})]
        self.assertEqual(
            [(item["seatTier"], item["drop"])
             for item in tracker_direct.find_fare_drops(CONFIG, previous, current)],
            [("SINGLE_SLEEPER", 100), ("SLEEPER", 80), ("SEATER", 50)],
        )
        selected = dict(CONFIG, seat_type="Single Sleeper")
        self.assertEqual(
            [item["seatTier"] for item in tracker_direct.find_fare_drops(selected, previous, current)],
            ["SINGLE_SLEEPER"],
        )

    def test_apify_fallback_reuses_same_trip_across_seat_preferences(self):
        self.config.write_text(json.dumps(dict(CONFIG, seat_type="Single Sleeper", use_apify_fallback=True)), encoding="utf-8")
        unpriced = bus({})
        unpriced["fareList"] = [700, 1200]
        with patch.multiple(tracker_direct, CONFIG_FILE=self.config, HISTORY_FILE=self.history,
                            NTFY_TOPIC="test-topic"), patch.dict("os.environ", {
                                "APIFY_TOKEN": "fake", "APIFY_ACTOR_ID": "actor",
                            }, clear=True), patch.object(
                                tracker_direct, "fetch_latest_buses", return_value=[unpriced]
                            ), patch("requests.post") as post:
            post.side_effect = [
                SimpleNamespace(status_code=200, json=lambda: [bus({"SINGLE_SLEEPER": 1200})],
                                raise_for_status=lambda: None),
                SimpleNamespace(status_code=200, json=lambda: [bus({"SINGLE_SLEEPER": 1100})],
                                raise_for_status=lambda: None),
                SimpleNamespace(status_code=200, raise_for_status=lambda: None),
            ]
            tracker_direct.main()
            self.config.write_text(json.dumps(dict(CONFIG, use_apify_fallback=True)), encoding="utf-8")
            tracker_direct.main()
        self.assertIn(b"Single Sleeper: Rs.1200 -> Rs.1100", post.call_args.kwargs["data"])
        self.assertEqual(json.loads(self.history.read_text(encoding="utf-8"))["provider"], "apify")

    def test_rejected_push_does_not_consume_drop(self):
        original = self.record_history({
            "signature": tracker_direct.search_signature_for(CONFIG),
            "buses": [bus({"SEATER": 900})],
        })
        rejected = requests.Response()
        rejected.status_code = 429
        current = [bus({"SEATER": 800})]
        with patch("requests.post", return_value=rejected), patch("time.sleep"):
            with self.assertRaisesRegex(RuntimeError, "HTTP 429"):
                self.run_direct(current)
        self.assertEqual(self.history.read_text(encoding="utf-8"), original)

    def test_large_alert_stays_under_ntfy_text_limit(self):
        previous = [bus({"SEATER": 900}, str(i)) for i in range(100)]
        current = [bus({"SEATER": 800}, str(i)) for i in range(100)]
        candidates = tracker_direct.find_fare_drops(CONFIG, previous, current)
        message = tracker_direct.format_alert_message(CONFIG, candidates)
        self.assertLessEqual(len(message.encode("utf-8")), 4096)
        self.assertIn("100 drops", message)
        self.assertIn("more", message)

    def test_duplicate_service_identity_does_not_compare_different_listings(self):
        old = bus({"SEATER": 1200})
        other = dict(bus({"SEATER": 850}), routeId=42)
        current = dict(bus({"SEATER": 850}), routeId=42)
        self.assertEqual(tracker_direct.find_fare_drops(CONFIG, [old, other], [current]), [])

    def test_unknown_seat_preference_fails_before_replacing_history(self):
        original = self.record_history({
            "signature": tracker_direct.search_signature_for(CONFIG),
            "buses": [bus({"SEATER": 900})],
        })
        self.config.write_text(json.dumps(dict(CONFIG, seat_type="Sleepre")), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "seat_type"):
            self.run_direct([bus({"SEATER": 900})])
        self.assertEqual(self.history.read_text(encoding="utf-8"), original)

    def test_new_fare_under_budget_alerts_only_on_entry(self):
        config = dict(CONFIG, target_fare=850)
        unrelated = bus({"SEATER": 1200}, "other")
        within_budget = bus({"SEATER": 800})
        results = tracker_direct.find_fare_drops(config, [unrelated], [within_budget])
        self.assertEqual([item["newFare"] for item in results], [800])
        self.assertIn("target", tracker_direct.format_alert_message(config, results))
        self.assertEqual(tracker_direct.find_fare_drops(config, [within_budget], [within_budget]), [])

    def test_redbus_response_missing_inventory_is_a_provider_error(self):
        with patch.object(redbus_client, "_request", return_value=SimpleNamespace(json=lambda: {"data": {}})):
            with self.assertRaisesRegex(redbus_client.RedbusError, "missing inventory"):
                redbus_client.fetch_raw_inventories(None, 111, 222, "07-Dec-2026", "Tuni", "Hyderabad")

    def test_protected_ntfy_topic_uses_bearer_token(self):
        accepted = requests.Response()
        accepted.status_code = 200
        with patch.dict("os.environ", {"NTFY_TOKEN": "example-test-token"}), \
                patch.object(tracker_direct, "NTFY_TOPIC", "https://notify.example.invalid/trips"), \
                patch("requests.post", return_value=accepted) as post:
            tracker_direct.send_android_alert(CONFIG, "fare dropped")
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer example-test-token")
        self.assertFalse(post.call_args.kwargs["allow_redirects"])

    def test_confirmed_sold_out_updates_availability_and_keeps_last_price(self):
        baseline = [bus({"SEATER": 900})]
        self.record_history({
            "signature": tracker_direct.search_signature_for(CONFIG),
            "buses": baseline,
        })
        with patch.object(tracker_direct, "send_android_alert") as send:
            self.run_direct([dict(bus({}), availableSeats=0)])
        data = json.loads(self.history.read_text(encoding="utf-8"))
        self.assertEqual(data["buses"], baseline)
        self.assertEqual(data["availability"]["status"], "sold_out")
        self.assertTrue(data["availability"]["buses"][0]["soldOut"])
        self.assertEqual(data["availability"]["buses"][0]["availableSeats"], 0)
        send.assert_not_called()

    def test_partial_sellout_preserves_sold_tier_baseline(self):
        self.record_history({
            "signature": tracker_direct.search_signature_for(CONFIG),
            "buses": [bus({"SEATER": 900, "SINGLE_SLEEPER": 1300})],
        })
        current = bus({"SEATER": 900})
        current["fareDetailsBySeatType"]["SINGLE_SLEEPER"] = [{"count": 0}]
        with patch.object(tracker_direct, "send_android_alert") as send:
            self.run_direct([current])
            send.assert_not_called()
            data = json.loads(self.history.read_text(encoding="utf-8"))
            self.assertEqual(data["buses"][0]["fareDetailsBySeatType"]["SINGLE_SLEEPER"][0]["originalPrice"], 1300)
            self.assertEqual(data["availability"]["buses"][0]["soldOutTiers"], ["SINGLE_SLEEPER"])
            self.run_direct([bus({"SEATER": 900, "SINGLE_SLEEPER": 1150})])
            self.assertIn("Single Sleeper: Rs.1300 -> Rs.1150", send.call_args.args[1])
