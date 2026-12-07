"""Validate redbus_client against the live site and print a comparison summary.

Usage:
    python src/verify_redbus.py            # uses config.json
    python src/verify_redbus.py 2026-11-25 # override travel date
"""

import json
import re
import sys
from collections import Counter
from pathlib import Path

import redbus_client
from tracker_direct import bus_is_sold_out, inventory_has_tier_fares, validate_config

REPO_ROOT = Path(__file__).resolve().parents[1]


def load_config():
    """Load config.json, tolerating the // comments used to document allowed values."""
    return redbus_client.load_jsonc(str(REPO_ROOT / "config.json"), {})


def tier_price(tiers, tier):
    """Read the fare out of the tier -> list-of-dicts shape the client emits."""
    entries = (tiers or {}).get(tier)
    if isinstance(entries, list):
        entries = entries[0] if entries else None
    if isinstance(entries, dict):
        return entries.get("originalPrice")
    return entries


def print_raw_fare_schema(inventory):
    """Report field names and shapes only, without dumping the raw response."""
    expected = Counter()
    fields = Counter()
    fare_field = "fareDetailsBySeatType"

    def inspect(record, prefix="", depth=0):
        if depth > 3:
            return
        items = record.items() if isinstance(record, dict) else ()
        for key, value in items:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,63}", key):
                continue
            path = f"{prefix}.{key}" if prefix else key
            if re.search(r"fare|price|seat|berth|sleeper", path, re.IGNORECASE):
                fields[(path, type(value).__name__)] += 1
            if isinstance(value, dict):
                inspect(value, path, depth + 1)
            elif isinstance(value, list) and value and isinstance(value[0], dict):
                inspect(value[0], f"{path}[]", depth + 1)

    for bus in inventory:
        if fare_field not in bus:
            expected["absent"] += 1
        else:
            raw = bus[fare_field]
            shape = "null" if raw is None else type(raw).__name__
            if isinstance(raw, (dict, list)) and not raw:
                shape = f"empty {shape}"
            expected[shape] += 1
        inspect(bus)

    print(f"Raw {fare_field}: " + ", ".join(f"{shape}={count}" for shape, count in sorted(expected.items())))
    print("Raw fare/seat field paths (types and occurrences):")
    for (path, kind), count in fields.most_common(50):
        print(f"  {path} [{kind}] {count}")



def print_boost_price_samples(inventory):
    """Show a bounded sample of the public fare field from each bus type."""
    samples = Counter()
    for bus in inventory:
        boost = bus.get("rdBoostInfo")
        prices = boost.get("seatPrices") if isinstance(boost, dict) else None
        if not isinstance(prices, str) or not prices.strip():
            continue
        bus_type = (
            "mixed" if bus.get("isSeater") and bus.get("isSleeper")
            else "sleeper" if bus.get("isSleeper")
            else "seater" if bus.get("isSeater")
            else "other"
        )
        if samples[bus_type] >= 2:
            continue
        samples[bus_type] += 1
        route_id = bus.get("routeId")
        route_id = route_id if type(route_id) is int else "unknown"
        # Keep the delimiters and short seat labels. Redact unrelated text and identifiers.
        preview = re.sub(r"[A-Za-z][A-Za-z0-9_]*", lambda m: (
            m[0] if re.fullmatch(r"(?i:[a-z]{1,4}|(?:single_|double_)?sleeper|seater|semi_sleeper|price|fare|amount|count)", m[0])
            else "<label>"
        ), prices[:240])
        preview = re.sub(r"\d{7,}", "<number>", preview)
        fare_list = bus.get("fareList")
        fares = [value for value in fare_list[:8] if type(value) in (int, float)] if isinstance(fare_list, list) else []
        suffix = " (truncated)" if len(prices) > 240 else ""
        print(
            f"rdBoostInfo.seatPrices sample: routeId={route_id}, inventory={bus_type}, "
            f"fareList={fares}, seatPrices={json.dumps(preview)}{suffix}"
        )


def main() -> int:
    config = load_config()
    date = sys.argv[1] if len(sys.argv) > 1 else config.get("dateOfJourney") or config.get("date")

    config["dateOfJourney"] = date
    validate_config(config)
    print(f"Route: {config['source']} -> {config['destination']}  date={date}\n")

    raw_inventory = []
    try:
        buses = redbus_client.fetch_buses(
            source=config["source"],
            destination=config["destination"],
            date_of_journey=date,
            from_city_id=config.get("fromCity"),
            to_city_id=config.get("toCity"),
            seat_layout_limit=config.get("seat_layout_limit", redbus_client.DEFAULT_LAYOUT_LIMIT),
            inspect_raw=raw_inventory.extend,
        )
    except Exception as error:
        print(f"\nFETCH FAILED: {type(error).__name__}: {error}")
        return 1

    if not buses:
        print("\nNo buses returned.")
        return 0

    if all(map(bus_is_sold_out, buses)):
        print(f"All {len(buses)} returned buses are sold out.")
        return 0

    if not inventory_has_tier_fares(buses):
        print(f"\nMissing seat-tier fares across all {len(buses)} buses.")
        print_raw_fare_schema(raw_inventory)
        print_boost_price_samples(raw_inventory)
        return 1

    print(f"\n{len(buses)} buses retrieved.\n")
    print(f"{'Operator':28} {'BusType':34} {'Dep':16} {'AC':4} {'Slp':4} {'Tiers'}")
    print("-" * 118)
    for bus in buses:
        tiers = ",".join(
            f"{tier}:{tier_price(bus.get('fareDetailsBySeatType'), tier)}"
            for tier in (bus.get("fareDetailsBySeatType") or {})
        )
        print(
            f"{(bus.get('travelsName') or '')[:27]:28} "
            f"{(bus.get('busType') or '')[:33]:34} "
            f"{(bus.get('departureTime') or '')[:15]:16} "
            f"{str(bus.get('isAc')):4} {str(bus.get('isSleeper')):4} {tiers}"
        )

    ac_sleeper_single = [
        b for b in buses
        if b.get("isAc") and "SINGLE_SLEEPER" in (b.get("fareDetailsBySeatType") or {})
    ]
    print(f"\nAC buses with SINGLE_SLEEPER tier: {len(ac_sleeper_single)}")
    for bus in ac_sleeper_single:
        price = tier_price(bus["fareDetailsBySeatType"], "SINGLE_SLEEPER")
        print(f"  {bus['travelsName']} @ {bus['departureTime']} -> Rs.{price}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
