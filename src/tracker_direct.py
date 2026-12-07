"""RedBus-direct tracker: fetches fares for free directly from redBus.

Compares explicit seat-tier fares and sends ntfy notifications.
Uses the optional Apify actor only when enabled or explicitly requested.

Usage:
    python src/tracker_direct.py
"""

import hashlib
import json
import math
import os
import re
import time
from collections import Counter
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import requests

import apify_client
import redbus_client

REPO_ROOT = Path(__file__).resolve().parents[1]

NTFY_TOPIC = os.environ.get("NTFY_TOPIC")

CONFIG_FILE = REPO_ROOT / "config.json"
HISTORY_FILE = REPO_ROOT / "data" / "history.json"

def load_json(filepath, default):
    if os.path.exists(filepath):
        with open(filepath, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def load_config(filepath=CONFIG_FILE):
    """Load config.json, allowing // comments so allowed values are discoverable."""
    return redbus_client.load_jsonc(str(filepath), {})


def fetch_latest_buses(config):
    """Drop-in replacement for the Apify fetch step."""
    journey_date = config.get("dateOfJourney", config.get("date", ""))
    return redbus_client.fetch_buses(
        source=config["source"],
        destination=config["destination"],
        date_of_journey=journey_date,
        from_city_id=config.get("fromCity"),
        to_city_id=config.get("toCity"),
        seat_layout_limit=config.get("seat_layout_limit", redbus_client.DEFAULT_LAYOUT_LIMIT),
        city_cache_file=str(REPO_ROOT / "data" / "cities.json"),
    )


SEAT_TIER_KEYS = {
    # redBus sells single and double berths as separate tiers with separate prices
    # (a bus offering SLEEPER at Rs.2500 also offers SINGLE_SLEEPER at Rs.2750), so
    # a plain "Sleeper" request deliberately covers both. Every bus in the baseline
    # that has SINGLE_SLEEPER also has SLEEPER, so this loses no coverage.
    "single sleeper": ["SINGLE_SLEEPER"],
    "double sleeper": ["SLEEPER"],
    "sleeper": ["SLEEPER", "SINGLE_SLEEPER"],
    "seater": ["SEATER"],
}

ALL_TIER_KEYS = ["SEATER", "SLEEPER", "SINGLE_SLEEPER"]


def resolve_tier_keys(seat_pref):
    """Map a seat preference to explicit inventory tiers."""
    parts = seat_pref if isinstance(seat_pref, (list, tuple)) else re.split(r"[,/&+]", str(seat_pref))
    names = [str(part).strip().lower() for part in parts]
    if names == ["any"]:
        return list(ALL_TIER_KEYS)
    if not names or any(name not in SEAT_TIER_KEYS for name in names):
        raise ValueError("Invalid seat_type. Use Any, Sleeper, Single Sleeper, Double Sleeper, or Seater.")
    return list(dict.fromkeys(tier for name in names for tier in SEAT_TIER_KEYS[name]))


def _tier_price(tiers, tier_key):
    """Read originalPrice out of the list-per-tier shape Apify also used."""
    entries = (tiers or {}).get(tier_key)
    if isinstance(entries, list) and entries:
        entry = entries[0]
    else:
        entry = entries
    if isinstance(entry, dict):
        if entry.get("count") == 0:
            return None
        entry = entry.get("originalPrice")
    if (isinstance(entry, (int, float)) and not isinstance(entry, bool)
            and math.isfinite(entry) and entry > 0):
        return entry
    return None


def bus_is_sold_out(bus):
    seats = bus.get("availableSeats")
    return bus.get("seatLayoutSoldOut") is True or (type(seats) is int and seats == 0)


def inventory_has_tier_fares(buses):
    return any(_tier_price(bus.get("fareDetailsBySeatType"), tier) is not None
               for bus in buses if not bus_is_sold_out(bus) for tier in ALL_TIER_KEYS)


def tracking_status(message):
    print(message)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"- {message}\n")


def _tier_count(tiers, tier_key):
    entries = (tiers or {}).get(tier_key)
    if isinstance(entries, list) and entries and isinstance(entries[0], dict):
        return entries[0].get("count")
    return None


def _bus_key(bus):
    """Prefer the service ID. The fare finder skips keys that still collide."""
    return (
        bus.get("travelsName"),
        bus.get("busType"),
        bus.get("departureTime"),
        bus.get("serviceId") or bus.get("routeId"),
    )


def positive_rupees(value, key):
    if isinstance(value, str) and value.isdecimal():
        value = int(value)
    if type(value) is not int or value <= 0:
        raise ValueError(f"{key} must be a positive whole rupee amount.")
    return value


def validate_config(config):
    if not isinstance(config, dict):
        raise ValueError("config.json must contain an object.")
    for field in ("active", "use_apify_fallback"):
        if field in config and type(config[field]) is not bool:
            raise ValueError(f"{field} must be true or false.")
    if not config.get("active", True):
        return
    for field in ("source", "destination"):
        city = config.get(field)
        if not isinstance(city, str) or not city.strip() or not city.isprintable() or len(city) > 100:
            raise ValueError(f"{field} must be a city name of up to 100 characters.")
    redbus_client.format_doj(config.get("dateOfJourney", config.get("date")) or "")
    if "seatType" in config:
        raise ValueError("Use seat_type in config.json.")
    resolve_tier_keys(config.get("seat_type", "Any"))
    if str(config.get("bus_ac_type", "Any")).strip().lower() not in {"any", "ac", "non-ac", "nonac", "non ac"}:
        raise ValueError("bus_ac_type must be Any, AC, or Non-AC.")
    positive_rupees(config.get("min_drop_amount", 50), "min_drop_amount")
    if config.get("target_fare") is not None:
        positive_rupees(config["target_fare"], "target_fare")


def find_fare_drops(config, previous_buses, current_buses, coverage=None):
    """Compare unambiguous seat-tier prices and optionally detect target entries."""
    min_drop = positive_rupees(config.get("min_drop_amount", 50), "min_drop_amount")
    target = config.get("target_fare")
    if target is not None:
        target = positive_rupees(target, "target_fare")
    ac_pref = str(config.get("bus_ac_type", "Any")).strip().lower()
    tiers = resolve_tier_keys(config.get("seat_type", "Any"))

    previous_by_key = {_bus_key(bus): bus for bus in previous_buses}
    ambiguous = {key for snapshot in (previous_buses, current_buses)
                 for key, count in Counter(map(_bus_key, snapshot)).items() if count > 1}
    candidates = []
    available = compared = 0
    for bus in current_buses:
        if bus_is_sold_out(bus):
            continue
        if ac_pref == "ac" and not bus.get("isAc"):
            continue
        if ac_pref in ("non-ac", "nonac", "non ac") and bus.get("isAc"):
            continue
        key = _bus_key(bus)
        if key in ambiguous:
            continue
        old_tiers = previous_by_key.get(key, {}).get("fareDetailsBySeatType")
        new_tiers = bus.get("fareDetailsBySeatType")
        for tier in tiers:
            new_price = _tier_price(new_tiers, tier)
            if new_price is None:
                continue
            available += 1
            old_price = _tier_price(old_tiers, tier)
            if old_price is not None:
                compared += 1
            drop = old_price - new_price if old_price is not None else None
            hit_target = target is not None and new_price <= target and (old_price is None or old_price > target)
            if not hit_target and (drop is None or drop < min_drop):
                continue
            candidates.append({
                "operator": bus.get("travelsName"), "busType": bus.get("busType"),
                "departureTime": bus.get("departureTime"), "seatTier": tier,
                "oldFare": old_price, "newFare": new_price, "drop": drop,
                "target": target if hit_target else None, "seatsAfter": _tier_count(new_tiers, tier),
            })

    if coverage is not None:
        coverage.update(available=available, compared=compared, ambiguous=len(ambiguous))
    return sorted(candidates, key=lambda candidate: (-(candidate["drop"] or 0), candidate["newFare"]))


def format_alert_message(config, candidates):
    if not candidates:
        return None

    source = config.get("source", "?")
    destination = config.get("destination", "?")
    journey_date = config.get("dateOfJourney", config.get("date", "")) or "unspecified"

    has_target = any(candidate["target"] is not None for candidate in candidates)
    title = "Bus fare alert" if has_target else "Bus fare drop"
    lines = [f"{title}: {source} to {destination} on {journey_date}"]
    if len(candidates) > 1:
        label = "matches" if has_target else "drops"
        lines[0] += f" ({len(candidates)} {label})"

    tier_labels = {
        "SINGLE_SLEEPER": "Single Sleeper",
        "SLEEPER": "Double Sleeper",
        "SEATER": "Seater",
    }

    for index, candidate in enumerate(candidates):
        tier = tier_labels.get(candidate["seatTier"], candidate["seatTier"])
        fare = f"Rs.{candidate['newFare']}"
        if candidate["oldFare"] is not None:
            fare = f"Rs.{candidate['oldFare']} -> {fare} (down Rs.{candidate['drop']})"
        if candidate["target"] is not None:
            fare += f" [target Rs.{candidate['target']}]"
        block = ["", f"- {candidate['operator']} ({candidate['busType']})",
                 f"  Departure: {candidate['departureTime']}", f"  {tier}: {fare}"]
        if candidate.get("seatsAfter") is not None:
            block.append(f"  Seats available: {candidate['seatsAfter']}")
        if len("\n".join(lines + block).encode("utf-8")) > 4000:
            lines.append(f"\n{len(candidates) - index} more matches. See the workflow log.")
            break
        lines.extend(block)

    return "\n".join(lines)


def publish_notification(message, title, priority, tags):
    ntfy_url = NTFY_TOPIC if "://" in NTFY_TOPIC else f"https://ntfy.sh/{NTFY_TOPIC}"
    endpoint = urlsplit(ntfy_url)
    if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None
            or endpoint.query or endpoint.fragment):
        raise RuntimeError("NTFY_TOPIC must be a topic name or an HTTPS URL without embedded credentials.")

    headers = {"Title": title, "Priority": priority, "Tags": tags}
    if token := os.environ.get("NTFY_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"

    for attempt in range(3):
        try:
            response = requests.post(
                ntfy_url, data=message.encode("utf-8"), headers=headers,
                timeout=15, allow_redirects=False,
            )
        except (requests.Timeout, requests.ConnectionError) as error:
            reason = type(error).__name__
        except requests.RequestException as error:
            raise RuntimeError(f"ntfy publish failed ({type(error).__name__}).") from None
        else:
            if 200 <= response.status_code < 300:
                return
            reason = f"HTTP {response.status_code}"
            if response.status_code != 429 and response.status_code < 500:
                break
        if attempt < 2:
            time.sleep(2 ** attempt)
    raise RuntimeError(f"ntfy publish failed ({reason}).")


def send_android_alert(config, message):
    seat_type = config.get("seat_type", "Any")
    title = f"Bus Fare ({seat_type}): {config['source']} to {config['destination']}"
    publish_notification(message, title, "high", "bus,money_with_wings")


def fetch_identity(config):
    """The fields that decide *what gets fetched*, and therefore what a snapshot means.

    seat_type and bus_ac_type are deliberately absent: they only filter the two
    snapshots during comparison, never the fetch. Both snapshots store the full
    inventory with every fare tier and isAc, so changing either filter can reuse an
    existing baseline instead of throwing it away.
    """
    return {
        "source": config.get("source"),
        "destination": config.get("destination"),
        "dateOfJourney": config.get("dateOfJourney", config.get("date", "")),
        "fromCity": config.get("fromCity"),
        "toCity": config.get("toCity"),
    }


def search_signature_for(config):
    """Signature stored beside the buses, describing which trip they belong to."""
    return json.dumps({"v": 2, "fetch": fetch_identity(config)}, sort_keys=True)


def _stored_fetch_identity(stored_signature):
    """Read the fetch identity out of a signature in either the current or legacy format."""
    try:
        parsed = json.loads(stored_signature or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None

    # Current format: {"v": 2, "fetch": {...}}
    if isinstance(parsed.get("fetch"), dict):
        return parsed["fetch"]

    # Legacy format: the flat Apify-style input plus the two filter strings. Buses in
    # a legacy baseline are still valid for the same trip, so adopt them rather than
    # forcing a needless re-baseline on upgrade.
    if "source" in parsed:
        identity = {key: parsed.get(key) for key in ("source", "destination", "dateOfJourney")}
        for key in ("fromCity", "toCity"):
            if key in parsed:
                identity[key] = parsed.get(key)
        return identity

    return None


def signature_buses_are_reusable(stored_signature, config):
    """True when a stored snapshot may be compared against the configured trip."""
    stored = _stored_fetch_identity(stored_signature)
    if not stored:
        return False

    current = fetch_identity(config)
    if any(stored.get(key) != current[key] for key in ("source", "destination", "dateOfJourney")):
        return False

    # Only enforced when the stored signature actually recorded city IDs.
    if any(key in stored for key in ("fromCity", "toCity")):
        if any(stored.get(key) != current[key] for key in ("fromCity", "toCity")):
            return False

    return True


def describe_signature_change(stored_signature, config):
    """Human-readable list of what changed about the trip, for logs and the push notice."""
    stored = _stored_fetch_identity(stored_signature) or {}
    current = fetch_identity(config)
    return [
        f"{key}: {stored.get(key)!r} -> {current[key]!r}"
        for key in sorted(current)
        if stored.get(key) != current[key]
    ]


def send_baseline_notice(config, changes):
    """Tell the phone that tracking restarted, so a silent reset is not a surprise.

    Low priority: this is informational, not an alert. A failure here must not
    stop the baseline from being written.
    """
    source = config.get("source", "?")
    destination = config.get("destination", "?")
    journey_date = config.get("dateOfJourney", config.get("date", "")) or "unspecified"

    lines = [
        f"Tracking restarted: {source} to {destination} on {journey_date}",
        "",
        "config.json changed, so a new baseline was saved.",
        "Fare comparison starts on the next run.",
    ]
    if changes:
        lines.append("")
        lines.extend(f"- {change}" for change in changes)

    try:
        publish_notification("\n".join(lines), f"Tracker re-baselined: {source} to {destination}",
                             "low", "arrows_counterclockwise")
    except RuntimeError as error:
        tracking_status(f"Could not send baseline notice. {error}")


def fetch_inventory(config, force_apify):
    if not force_apify:
        try:
            direct = fetch_latest_buses(config)
        except redbus_client.RedbusError:
            if not config.get("use_apify_fallback"):
                raise
            tracking_status("redBus request failed. Trying the configured Apify fallback.")
        else:
            if (not direct or inventory_has_tier_fares(direct) or all(map(bus_is_sold_out, direct))
                    or not config.get("use_apify_fallback")):
                return direct, "redbus", None
            tracking_status(f"Missing seat-tier fares across {len(direct)} redBus buses. Trying Apify.")

    actor_request = apify_client.actor_input(config)
    signature = json.dumps([os.environ.get("APIFY_ACTOR_ID"), actor_request], sort_keys=True)
    return apify_client.fetch(actor_request), "apify", hashlib.sha256(signature.encode()).hexdigest()


def write_snapshot(snapshot):
    HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", dir=HISTORY_FILE.parent, delete=False) as handle:
        pending = Path(handle.name)
        try:
            json.dump(snapshot, handle, indent=2)
            handle.close()
            pending.replace(HISTORY_FILE)
        finally:
            handle.close()
            pending.unlink(missing_ok=True)


def sold_out_tiers(bus):
    fares = bus.get("fareDetailsBySeatType")
    return [tier for tier in ALL_TIER_KEYS if _tier_count(fares, tier) == 0]


def latest_availability(signature, provider, buses, status):
    return {
        "signature": signature, "provider": provider, "status": status,
        "buses": [
            {"service": _bus_key(bus),
             "availableSeats": 0 if bus_is_sold_out(bus) else bus.get("availableSeats"),
             "soldOut": bus_is_sold_out(bus), "soldOutTiers": sold_out_tiers(bus)}
            for bus in buses
        ],
    }


def preserve_sold_out_fares(previous_buses, current_buses):
    old_keys = Counter(map(_bus_key, previous_buses))
    current_keys = Counter(map(_bus_key, current_buses))
    previous_by_key = {_bus_key(bus): bus for bus in previous_buses}
    baseline = []
    for bus in current_buses:
        key = _bus_key(bus)
        prior = previous_by_key.get(key) if old_keys[key] == current_keys[key] == 1 else None
        if prior and bus_is_sold_out(bus):
            baseline.append(prior)
        elif prior and (sold_tiers := sold_out_tiers(bus)):
            fares = dict(bus["fareDetailsBySeatType"])
            previous_fares = prior.get("fareDetailsBySeatType") or {}
            for tier in sold_tiers:
                if _tier_price(previous_fares, tier) is not None:
                    fares[tier] = previous_fares[tier]
            baseline.append(dict(bus, fareDetailsBySeatType=fares))
        else:
            baseline.append(bus)
    return baseline


def main(force_apify=False):
    config = load_config(CONFIG_FILE)
    validate_config(config)
    if not config.get("active", True):
        print("Tracker is paused in config.json. Exiting.")
        return

    if not NTFY_TOPIC:
        raise RuntimeError("NTFY_TOPIC is required when tracking is active.")

    search_signature = search_signature_for(config)

    history = load_json(HISTORY_FILE, {})
    try:
        current_buses, provider, provider_signature = fetch_inventory(config, force_apify)
    except redbus_client.RedbusError as error:
        tracking_status(f"Fare fetch failed. History preserved. {error}")
        raise

    if not current_buses or all(map(bus_is_sold_out, current_buses)):
        sold_out = bool(current_buses)
        status = "sold_out" if sold_out else "no_services"
        availability = latest_availability(search_signature, provider, current_buses, status)
        write_snapshot({**history, "availability": availability})
        outcome = f"All {len(current_buses)} returned buses are sold out" if sold_out else f"{provider} returned no buses"
        tracking_status(f"{outcome}. Availability updated. Fare history preserved.")
        return
    if not inventory_has_tier_fares(current_buses):
        message = f"Missing seat-tier fares across {len(current_buses)} buses. History preserved."
        tracking_status(message)
        raise redbus_client.RedbusError(message)

    previous_signature = history.get("signature")
    same_trip = bool(previous_signature) and signature_buses_are_reusable(previous_signature, config)
    same_provider = history.get("provider", "redbus") == provider and history.get("provider_signature") == provider_signature
    reusable = same_trip and same_provider
    signature_changed = bool(previous_signature) and not same_trip
    signature_changes = (
        describe_signature_change(previous_signature, config)
        if signature_changed
        else []
    )

    if signature_changed:
        print("Trip changed since the last run:")
        for change in signature_changes:
            print(f"  {change}")
        print("Discarding the old baseline; this run establishes a new one.")
    elif history and not previous_signature:
        print("Stored history has no signature (older format); treating this run as a fresh baseline.")

    previous_buses = history.get("buses", []) if reusable else []

    if same_trip and not same_provider:
        tracking_status(f"Fare source or actor parameters changed. Establishing a {provider} baseline.")

    if previous_buses and not inventory_has_tier_fares(previous_buses):
        tracking_status("Previous snapshot has no seat-tier fares. Establishing a new baseline.")
        previous_buses = []

    priced_buses = sum(inventory_has_tier_fares([bus]) for bus in current_buses)
    tracking_status(f"{provider} | Buses fetched: {len(current_buses)} | Buses with tier fares: {priced_buses}")
    if previous_buses:
        coverage = {}
        candidates = find_fare_drops(config, previous_buses, current_buses, coverage)
        tracking_status(
            f"Eligible tiers: {coverage['available']} | Compared tiers: {coverage['compared']} | "
            f"Ambiguous service keys: {coverage['ambiguous']} | Alert matches: {len(candidates)}"
        )
        message = format_alert_message(config, candidates)

        if message:
            print(f"Found {len(candidates)} alert match(es):")
            for candidate in candidates:
                print(f"  {candidate['operator']} | {candidate['departureTime']} | "
                      f"{candidate['seatTier']} | {candidate['oldFare']} -> {candidate['newFare']}")
            try:
                send_android_alert(config, message)
            except RuntimeError as error:
                tracking_status(f"Alert rejected. History preserved. {error}")
                raise
            tracking_status("ntfy accepted the fare alert.")
            print(message)
        else:
            if coverage["compared"]:
                tracking_status("No qualifying fare changes.")
            else:
                tracking_status("No matching seat tiers in both snapshots.")
    else:
        if signature_changed:
            print("Baseline reset after a config change; no comparison this run.")
            send_baseline_notice(config, signature_changes)
        else:
            tracking_status("Establishing a baseline for the next run.")

    write_snapshot({
        **history, "signature": search_signature, "provider": provider,
        "provider_signature": provider_signature,
        "buses": preserve_sold_out_fares(previous_buses, current_buses),
        "availability": latest_availability(search_signature, provider, current_buses, "available"),
    })


if __name__ == "__main__":
    main()
