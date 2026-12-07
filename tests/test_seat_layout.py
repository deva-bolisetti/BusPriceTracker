import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import redbus_client


def seat(kind, double, price, available=True):
    return {"IsAvailable": available, "IsDoubleBirth": double, "OP": price,
            "fares": {"seatType": kind, "basicFare": price, "amount": price + 100}}


class SeatLayoutTest(unittest.TestCase):
    def test_uses_displayed_fares_excludes_sold_and_separates_berths(self):
        bus = {"routeId": 37691223, "operatorId": 20437}
        payload = {"RouteId": 37691223, "services": [{"RouteId": 37691223, "seatlist": [
            seat("SLEEPER", False, 2413), seat("SLEEPER", False, 1864),
            seat("SLEEPER", True, 2016), seat("SLEEPER", True, 1713),
            seat("SEATER", False, 1015), seat("SEATER", False, 1184),
            seat("SEATER", False, 600, False), seat("SLEEPER", None, 700),
        ]}]}
        session = Mock()
        session.post.return_value.status_code = 200
        session.post.return_value.json.return_value = payload
        tiers, sold_out = redbus_client.fetch_layout_fares(session, bus, 335, 124, "2026-12-07")
        self.assertFalse(sold_out)
        self.assertEqual(tiers, {
            "SEATER": [{"originalPrice": 1015, "count": 2}],
            "SINGLE_SLEEPER": [{"originalPrice": 1864, "count": 2}],
            "SLEEPER": [{"originalPrice": 1713, "count": 2}],
        })
        request = session.post.call_args
        self.assertTrue(request.args[0].endswith("/rpw/api/connectingSeatLayout"))
        self.assertEqual(request.kwargs["json"]["legs"][0]["routeId"], 37691223)

    def test_layout_for_a_different_route_is_rejected(self):
        session = Mock()
        session.post.return_value.status_code = 200
        session.post.return_value.json.return_value = {"services": [
            {"RouteId": 1234, "seatlist": [seat("SEATER", False, 900)]},
        ]}
        with self.assertRaisesRegex(redbus_client.RedbusError, "route"):
            redbus_client.fetch_layout_fares(session, {"routeId": 37691223, "operatorId": 20437},
                                            335, 124, "2026-12-07")


    def test_fetch_buses_uses_layout_for_missing_tiers_and_respects_cap(self):
        search = [
            {"routeId": 1, "operatorId": 8, "fareList": [1200], "availableSeats": 12},
            {"routeId": 2, "operatorId": 9, "fareList": [500], "availableSeats": 5},
            {"routeId": 3, "operatorId": 10, "fareList": [600], "availableSeats": 5,
             "fareDetailsBySeatType": {"SEATER": [{"originalPrice": 600}]}},
        ]
        session = Mock()
        session.post.return_value.status_code = 200
        session.post.return_value.json.return_value = {"services": [
            {"RouteId": 2, "seatlist": [seat("SLEEPER", False, 1300)]},
        ]}
        with patch.object(redbus_client, "build_session", return_value=session), patch.object(
            redbus_client, "fetch_raw_inventories", return_value=search
        ), patch.object(redbus_client, "load_city_cache", return_value={}), patch.object(
            redbus_client, "save_city_cache"
        ):
            results = redbus_client.fetch_buses("Tuni", "Hyderabad", "2026-12-07", 335, 124,
                                              seat_layout_limit=1)
        by_route = {bus["routeId"]: bus["fareDetailsBySeatType"] for bus in results}
        self.assertEqual(by_route[1], {})
        self.assertEqual(by_route[2]["SINGLE_SLEEPER"][0]["originalPrice"], 1300)
        self.assertEqual(by_route[3]["SEATER"][0]["originalPrice"], 600)
        self.assertEqual(session.post.call_count, 1)

    def test_sold_out_layout_has_explicit_zero_counts_but_empty_layout_is_unknown(self):
        session = Mock()
        session.post.return_value.status_code = 200
        bus = {"routeId": 37691223, "operatorId": 20437}
        for seats, expected in [
            ([seat("SLEEPER", False, 2413, False)], ({"SINGLE_SLEEPER": [{"count": 0}]}, True)),
            ([], ({}, False)),
        ]:
            session.post.return_value.json.return_value = {
                "services": [{"RouteId": 37691223, "seatlist": seats}],
            }
            self.assertEqual(
                redbus_client.fetch_layout_fares(session, bus, 335, 124, "2026-12-07"),
                expected,
            )
