"""Fetch inventory through the optional Apify actor."""

import os
from urllib.parse import urlsplit

import requests

from redbus_client import RedbusError


def actor_input(config):
    return {
        "source": config["source"],
        "destination": config["destination"],
        "dateOfJourney": config.get("dateOfJourney", config.get("date", "")),
        "pageSize": config.get("pageSize", 20),
        "maxItems": config.get("maxItems", 100),
        "country": config.get("country", "india"),
        "proxyConfiguration": config.get("proxyConfiguration", {"useApifyProxy": True}),
    }


def fetch(actor_request):
    token = os.environ.get("APIFY_TOKEN")
    actor_id = os.environ.get("APIFY_ACTOR_ID")
    if not token or not actor_id:
        raise RedbusError("Apify requires APIFY_TOKEN and APIFY_ACTOR_ID.")

    base = (os.environ.get("APIFY_API_URL") or "https://api.apify.com").rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment:
        raise RedbusError("APIFY_API_URL must be an HTTPS endpoint without embedded credentials.")
    if any(character in actor_id for character in "/?#"):
        raise RedbusError("Invalid APIFY_ACTOR_ID.")

    try:
        response = requests.post(
            f"{base}/v2/acts/{actor_id}/run-sync-get-dataset-items",
            headers={"Authorization": f"Bearer {token}"},
            json=actor_request,
            timeout=120,
            allow_redirects=False,
        )
        response.raise_for_status()
        if response.status_code != 200:
            raise RedbusError(f"Apify returned HTTP {response.status_code}.")
        data = response.json()
    except (requests.RequestException, ValueError) as error:
        raise RedbusError(f"Apify request failed ({type(error).__name__}).") from None
    if isinstance(data, dict):
        data = data.get("items")
    if not isinstance(data, list) or any(not isinstance(bus, dict) for bus in data):
        raise RedbusError("Apify returned an invalid inventory response.")
    return data
