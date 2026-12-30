#!/usr/bin/env python3
"""Optional crowd-talk tool backed by the AssetFeed API.

Answers "was this coin talked about more than usual?" from daily data: the
number of posts mentioning the coin and the AssetFeed Sentiment Index
(0 very bearish, 100 very bullish). The data is daily and can be late, so the
answer always names the day it is about.

Needs ASSETFEED_API_KEY. API: https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=hashtrade
"""

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from statistics import median
from typing import Any, Dict

from strands import tool

BASE_URL = "https://api.assetfeed.com/api/v2"
DAYS = 7
MIN_EARLIER_DAYS = 3  # fewer earlier days than this is not a "usual" level
MIN_USUAL_MENTIONS = 20  # below this, ratios are mostly noise
UNUSUAL_RATIO = 1.5  # wide enough to ignore the mild weekend dip in coins
CACHE_SECONDS = 12 * 3600  # daily data, and the agent wakes every few minutes
RETRY_SECONDS = 3600  # a key has a request limit, so a failure waits too

_cache: Dict[str, tuple] = {}


def _get(endpoint: str, params: Dict[str, Any]) -> Any:
    url = f"{BASE_URL}/{endpoint}?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    # Unredirected, so the key is never forwarded to another host.
    request.add_unredirected_header(
        "Authorization", f"Bearer {os.environ['ASSETFEED_API_KEY']}"
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as e:
        try:
            code = json.load(e)["error"]["code"]
        except Exception:
            code = e.reason
        if e.code in (401, 403):
            raise RuntimeError(
                f"AssetFeed refused the API key (HTTP {e.code}), check ASSETFEED_API_KEY"
            ) from None
        if e.code == 429:
            raise RuntimeError(
                "AssetFeed: the request limit of this key is reached (HTTP 429), try again later"
            ) from None
        raise RuntimeError(f"AssetFeed returned HTTP {e.code} ({code})") from None

    if not payload.get("success"):
        raise RuntimeError("AssetFeed request was not successful")
    return payload["data"]


def _latest_and_earlier(series: list) -> tuple:
    """Split a daily series into its latest day and the values before it.

    A null value means too few posts to tell, so it is dropped, never read as 0.
    """
    points = sorted((p["date"], p["value"]) for p in series if p["value"] is not None)
    if not points:
        return None, None, []
    day, value = points[-1]
    return day, value, [v for _, v in points[:-1]]


def _describe_mentions(value: int, earlier: list) -> str:
    text = f"{value:,} mentions"
    if len(earlier) < MIN_EARLIER_DAYS or median(earlier) < MIN_USUAL_MENTIONS:
        return f"{text}. Too little history to compare."

    usual = median(earlier)
    ratio = value / usual
    if ratio >= UNUSUAL_RATIO:
        verdict = "louder than usual"
    elif ratio <= 1 / UNUSUAL_RATIO:
        verdict = "quieter than usual"
    else:
        verdict = "about the usual level"
    return (
        f"{text}, {ratio:.2f}x the median of the {len(earlier)} earlier days "
        f"({usual:,.0f}): {verdict}."
    )


def _describe_sentiment(identifier: str, day: str) -> str:
    try:
        series = _get(
            "get_chart_data",
            {"class": "crypto", "identifier": identifier, "kind": "index", "days": DAYS},
        )["series"]
    except Exception as e:
        return f"Sentiment Index: not available ({e})."

    values = {p["date"]: p["value"] for p in series}
    if values.get(day) is None:
        return "Sentiment Index: too few posts to tell on this day."

    text = f"Sentiment Index: {values[day]} (0 very bearish, 100 very bullish)"
    earlier = [v for d, v in values.items() if d < day and v is not None]
    if len(earlier) >= MIN_EARLIER_DAYS:
        text += f", median of the earlier days {median(earlier):g}"
    return text + "."


def _lookup(coin: str) -> str:
    details = _get("get_crypto_details", {"identifier": coin})
    name = f"{details['name']} ({details['symbol']})"

    series = _get(
        "get_chart_data",
        {"class": "crypto", "identifier": details["symbol"], "kind": "mentions", "days": DAYS},
    )["series"]
    day, value, earlier = _latest_and_earlier(series)
    if day is None:
        raise RuntimeError(f"AssetFeed has no mention data for {name}")

    return "\n".join(
        [
            f"{name}, {day} (UTC), the latest day with data:",
            _describe_mentions(value, earlier),
            _describe_sentiment(details["symbol"], day),
            "Daily crowd talk for context, not live and not a trading signal.",
        ]
    )


@tool
def coin_buzz(coin: str) -> Dict[str, Any]:
    """Check whether a coin was talked about more or less than usual.

    Uses daily AssetFeed data for the latest day available, which is not today
    and may not be yesterday. Treat it as background context only: it is not a
    price and not a buy or sell signal.

    Args:
        coin: Ticker, trading pair or AssetFeed slug, e.g. "BTC", "BTC/USDT",
            "bitcoin".
    """
    if not os.getenv("ASSETFEED_API_KEY"):
        return {"status": "error", "content": [{"text": "ASSETFEED_API_KEY is not set"}]}

    base = coin.split("/")[0].strip()
    key = base.lower()
    cached = _cache.get(key)
    if cached and time.monotonic() < cached[0]:
        return {"status": cached[1], "content": [{"text": cached[2]}]}

    try:
        status, text, keep = "success", _lookup(base), CACHE_SECONDS
    except Exception as e:
        status, text, keep = "error", f"coin_buzz failed: {e}", RETRY_SECONDS

    _cache[key] = (time.monotonic() + keep, status, text)
    return {"status": status, "content": [{"text": text}]}
