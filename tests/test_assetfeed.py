"""Tests for the optional coin_buzz tool. The API is mocked, no key or network is needed.

Run with: python -m unittest discover -s tests
"""

import io
import json
import os
import unittest
import urllib.error
from datetime import date, datetime, timedelta, timezone
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from server.tools import assetfeed

# Data arrives late, so the mocked week ends the day before yesterday.
LAST_DAY = datetime.now(timezone.utc).date() - timedelta(days=2)


def series(values, last_day=LAST_DAY):
    first = last_day - timedelta(days=len(values) - 1)
    return [
        {"date": (first + timedelta(days=i)).isoformat(), "value": v}
        for i, v in enumerate(values)
    ]


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class FakeApi:
    def __init__(self, mentions, index=None, errors=None):
        self.mentions = mentions
        self.index = index
        self.errors = errors or {}
        self.requests = []

    def __call__(self, request, timeout=None):
        url = urlsplit(request.full_url)
        endpoint = url.path.rsplit("/", 1)[-1]
        params = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.requests.append((endpoint, params, dict(request.header_items())))

        name = params.get("kind", endpoint)
        if name in self.errors:
            status, code = self.errors[name]
            body = json.dumps({"success": False, "error": {"code": code, "message": code}})
            raise urllib.error.HTTPError(
                request.full_url, status, code, {}, io.BytesIO(body.encode())
            )

        if endpoint == "get_crypto_details":
            data = {"id": 1, "symbol": "BTC", "name": "Bitcoin"}
        else:
            values = self.mentions if params["kind"] == "mentions" else self.index
            data = {"kind": params["kind"], "series": values}
        return FakeResponse(json.dumps({"success": True, "data": data, "meta": None}).encode())


class CoinBuzzTest(unittest.TestCase):
    def setUp(self):
        assetfeed._cache.clear()
        env = mock.patch.dict(os.environ, {"ASSETFEED_API_KEY": "test-key"})
        env.start()
        self.addCleanup(env.stop)

    def call(self, api, coin="BTC/USDT"):
        with mock.patch("urllib.request.urlopen", api):
            result = assetfeed.coin_buzz(coin=coin)
        return result["status"], result["content"][0]["text"]

    def test_louder_than_usual(self):
        api = FakeApi(
            series([100, 110, 90, 100, 105, 95, 300]),
            series([50, 52, 48, 50, 51, 49, 71]),
        )
        status, text = self.call(api)

        self.assertEqual(status, "success")
        self.assertIn("Bitcoin (BTC)", text)
        self.assertIn(LAST_DAY.isoformat(), text)
        self.assertIn("300 mentions", text)
        self.assertIn("3.00x the median of the 6 earlier days (100)", text)
        self.assertIn("louder than usual", text)
        self.assertIn("Sentiment Index: 71", text)
        self.assertIn("median of the earlier days 50", text)
        self.assertIn("not a trading signal", text)

    def test_requests_follow_the_api(self):
        api = FakeApi(series([100] * 7), series([50] * 7))
        self.call(api)

        self.assertEqual(
            [(endpoint, params) for endpoint, params, _ in api.requests],
            [
                ("get_crypto_details", {"identifier": "BTC"}),
                ("get_chart_data", {"class": "crypto", "identifier": "BTC", "kind": "mentions", "days": "7"}),
                ("get_chart_data", {"class": "crypto", "identifier": "BTC", "kind": "index", "days": "7"}),
            ],
        )
        for _, _, headers in api.requests:
            self.assertEqual(headers["Authorization"], "Bearer test-key")

    def test_quieter_and_usual(self):
        quiet = FakeApi(series([100] * 6 + [40]), series([50] * 7))
        self.assertIn("quieter than usual", self.call(quiet)[1])

        assetfeed._cache.clear()
        same = FakeApi(series([100] * 6 + [120]), series([50] * 7))
        self.assertIn("about the usual level", self.call(same)[1])

    def test_mild_weekend_dip_is_not_a_signal(self):
        # Coins are talked about a little less on Saturday and Sunday.
        monday = date(2026, 1, 5)
        for offset in range(7):
            last_day = monday + timedelta(days=offset)
            days = [last_day - timedelta(days=6 - i) for i in range(7)]
            values = [750 if d.weekday() >= 5 else 1000 for d in days]
            assetfeed._cache.clear()
            api = FakeApi(series(values, last_day), series([50] * 7, last_day))
            with self.subTest(ends_on=last_day.strftime("%A")):
                self.assertIn("about the usual level", self.call(api)[1])

    def test_null_days_are_not_zeros(self):
        api = FakeApi(
            series([100, 100, None, 100, 100, 100, 100]),
            series([60, 62, None, 58, 60, 60, None]),
        )
        _, text = self.call(api)

        self.assertIn("median of the 5 earlier days (100)", text)
        self.assertIn("Sentiment Index: too few posts to tell on this day", text)
        self.assertNotIn("Sentiment Index: 0", text)

    def test_null_in_the_middle_is_left_out_of_the_median(self):
        api = FakeApi(series([100] * 7), series([60, 62, None, 58, 60, 60, 55]))
        _, text = self.call(api)

        self.assertIn("median of the earlier days 60", text)

    def test_latest_mentions_missing_uses_the_day_before(self):
        api = FakeApi(series([100] * 6 + [None]), series([50] * 7))
        _, text = self.call(api)

        self.assertIn((LAST_DAY - timedelta(days=1)).isoformat(), text)
        self.assertNotIn(LAST_DAY.isoformat(), text)
        self.assertNotIn(" 0 mentions", text)

    def test_too_few_days_or_mentions_gives_no_verdict(self):
        short = FakeApi(series([100, 100, 500]), series([50] * 3))
        _, text = self.call(short)
        self.assertIn("Too little history to compare", text)

        assetfeed._cache.clear()
        tiny = FakeApi(series([2, 3, 2, 3, 2, 3, 9]), series([None] * 7))
        _, text = self.call(tiny)
        self.assertIn("Too little history to compare", text)
        self.assertNotIn("louder", text)

    def test_missing_sentiment_keeps_the_mentions(self):
        api = FakeApi(series([100] * 7), errors={"index": (422, "no_data")})
        status, text = self.call(api)

        self.assertEqual(status, "success")
        self.assertIn("100 mentions", text)
        self.assertIn("Sentiment Index: not available", text)

    def test_api_error_is_reported(self):
        api = FakeApi([], errors={"get_crypto_details": (429, "credits_exhausted")})
        status, text = self.call(api)

        self.assertEqual(status, "error")
        self.assertIn("request limit", text)
        self.assertNotIn("credits", text)
        self.assertNotIn("test-key", text)

    def test_refused_key_is_named(self):
        api = FakeApi([], errors={"get_crypto_details": (401, "invalid_api_key")})
        status, text = self.call(api)

        self.assertEqual(status, "error")
        self.assertIn("refused the API key", text)
        self.assertIn("ASSETFEED_API_KEY", text)

    def test_a_failure_is_not_asked_again_at_once(self):
        api = FakeApi([], errors={"get_crypto_details": (429, "credits_exhausted")})
        first = self.call(api)

        self.assertEqual(self.call(api), first)
        self.assertEqual(len(api.requests), 1)

    def test_answer_is_kept_for_twelve_hours(self):
        api = FakeApi(series([100] * 7), series([50] * 7))
        with mock.patch.object(assetfeed.time, "monotonic", return_value=1000.0) as clock:
            self.call(api)
            clock.return_value += 11 * 3600
            self.call(api)
            self.assertEqual(len(api.requests), 3)
            clock.return_value += 2 * 3600
            self.call(api)
        self.assertEqual(len(api.requests), 6)

    def test_empty_series(self):
        status, text = self.call(FakeApi([], []))

        self.assertEqual(status, "error")
        self.assertIn("no mention data", text)

    def test_repeat_calls_are_cached(self):
        api = FakeApi(series([100] * 7), series([50] * 7))
        self.call(api)
        self.call(api)

        self.assertEqual(len(api.requests), 3)

    def test_without_a_key_nothing_is_requested(self):
        os.environ.pop("ASSETFEED_API_KEY")
        api = FakeApi(series([100] * 7), series([50] * 7))
        status, text = self.call(api)

        self.assertEqual(status, "error")
        self.assertIn("ASSETFEED_API_KEY", text)
        self.assertEqual(api.requests, [])


class AgentWiringTest(unittest.TestCase):
    def tools_and_prompt(self, env):
        from server import main

        with mock.patch.dict(os.environ, env), mock.patch.object(main, "Agent") as agent:
            if "ASSETFEED_API_KEY" not in env:
                os.environ.pop("ASSETFEED_API_KEY", None)
            main.create_trading_agent({"provider": "openai", "openaiKey": "test"})
        kwargs = agent.call_args.kwargs
        return [t.tool_name for t in kwargs["tools"]], kwargs["system_prompt"]

    def setUp(self):
        fake = mock.patch("strands.models.openai.OpenAIModel")
        fake.start()
        self.addCleanup(fake.stop)

    def test_tool_is_added_only_with_a_key(self):
        tools, prompt = self.tools_and_prompt({})
        self.assertNotIn("coin_buzz", tools)
        self.assertNotIn("coin_buzz", prompt)

        tools, prompt = self.tools_and_prompt({"ASSETFEED_API_KEY": "test-key"})
        self.assertIn("coin_buzz", tools)
        self.assertIn("coin_buzz", prompt)


if __name__ == "__main__":
    unittest.main()
