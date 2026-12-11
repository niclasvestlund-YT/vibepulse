"""Run offline with python3 -B -m unittest discover -s work/board -p test_billing_sources.py."""
import io
import json
import unittest
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import billing_sources as source


NOW = int(datetime(2026, 11, 29, 14, 35, tzinfo=timezone.utc).timestamp())
START = int(datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp())
TOKEN = "test-private-sentinel"


class FixtureOpener:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []

    def open(self, request, timeout):
        self.requests.append(request)
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return io.BytesIO(json.dumps(response).encode())


def read(provider, *responses, now=NOW, env=None):
    transport = FixtureOpener(*responses)
    if env is None:
        env = {source.KEYS[provider]: TOKEN}
    rows = source.collect(now, env=env, opener=transport, providers=[provider])
    return rows[provider], transport.requests


def costs(*values, **kwargs):
    return {"data": [{"results": [{"amount": {"currency": "usd", "value": v}} for v in values]}],
            "has_more": False, **kwargs}


class BillingTests(unittest.TestCase):
    def test_missing_keys_skip_all_requests(self):
        transport = FixtureOpener()
        rows = source.collect(NOW, env={}, opener=transport)
        self.assertEqual(set(rows), set(source.KEYS))
        self.assertFalse(transport.requests)
        for row in rows.values():
            self.assertEqual(row["state"], "unconfigured")
            self.assertIsNone(row["observed_at"])

    def test_elevenlabs_overage_and_optional_reset(self):
        row, requests = read("elevenlabs", {"character_count": 1500, "character_limit": 1000})
        self.assertEqual((row["unit"], row["metrics"]), ("characters", dict(used=1500, limit=1000, remaining=0, reset_at=None)))
        self.assertEqual(row["observed_at"], NOW)
        self.assertEqual(requests[0].get_header("Xi-api-key"), TOKEN)
        row, _ = read("elevenlabs", {"character_count": 0, "character_limit": 200, "next_character_count_reset_unix": NOW+60})
        self.assertEqual(row["metrics"]["remaining"], 200)
        self.assertEqual(row["metrics"]["reset_at"], NOW+60)

    def test_openrouter_account_can_have_negative_balance(self):
        row, requests = read("openrouter", {"data": {"total_credits": 2.4, "total_usage": 3.61}})
        self.assertEqual(row["metrics"], dict(purchased=2.4, used=3.61, balance=-1.21))
        self.assertEqual(requests[0].full_url, "https://openrouter.ai/api/v1/credits")

    def test_opens_only_explicit_non_demo_openpulse_account(self):
        env = {"OPENPULSE_PORT": "9990", "OPENROUTER_MANAGEMENT_KEY": TOKEN}
        account = dict(demo=False, schema=1, currency="USD", accountEnabled=True, accountState="fresh",
                       accountAgeSeconds=12.5, accountBalance=84, limitRemaining=5)
        row, requests = read("openrouter", account, env=env)
        self.assertEqual(row["source"], "OpenPulse")
        self.assertEqual(row["observed_at"], NOW-13)
        self.assertEqual(row["metrics"], {"balance": 84})
        self.assertEqual(requests[0].full_url, "http://127.0.0.1:9990/api/openpulse")
        self.assertIsNone(requests[0].get_header("Authorization"))
        for overrides in (dict(demo=True), dict(accountEnabled=False), dict(accountState="stale"),
                          dict(accountAgeSeconds=400), dict(accountBalance=None)):
            with self.subTest(overrides=overrides):
                row, _ = read("openrouter", {**account, **overrides}, env=env)
                self.assertEqual(row["state"], "unavailable")
                self.assertEqual(row["metrics"], {})

    def test_anthropic_cent_conversion_utc_period_and_source_timestamp(self):
        stamp = "2026-11-29T10:02:00Z"
        page = {"data": [{"cost": {"currency": "USD", "amount": "41280.000000"}}],
                "data_refreshed_at": stamp, "has_more": False}
        row, requests = read("anthropic_api", page)
        query = parse_qs(urlsplit(requests[0].full_url).query)
        self.assertEqual(query["starting_at"], ["2026-11-01T00:00:00Z"])
        self.assertEqual(query["ending_at"], ["2026-11-29T14:00:00Z"])
        self.assertEqual(query["products[]"], ["messages_api", "message_batches_api", "managed_agents_api"])
        self.assertEqual(row["metrics"], dict(spend=412.8, period_start=START, period_end=NOW-35*60))
        self.assertEqual(row["observed_at"], source.report_stamp(stamp))
        self.assertEqual(row["fetched_at"], NOW)
        row, requests = read("anthropic_api", now=START+300)
        self.assertEqual((row["state"], requests), ("unavailable", []))

    def test_openai_paginates_in_usd_and_only_reports_observed_zero(self):
        first = costs(0.50, 0.27, has_more=True, next_page="more")
        row, requests = read("openai_api", first, costs(3))
        self.assertEqual(row["metrics"], dict(spend=3.77, period_start=START, period_end=NOW))
        self.assertEqual(parse_qs(urlsplit(requests[1].full_url).query)["page"], ["more"])
        for page, state in ((costs(0), "fresh"), (costs(), "unavailable")):
            row, _ = read("openai_api", page)
            self.assertEqual(row["state"], state)

    def test_partial_cost_results_never_published(self):
        first = costs(5, has_more=True, next_page="repeat")
        for response in (first, costs(0, has_more=True, next_page=None),
                         {"data": [{"results": [{"amount": {"currency": "eur", "value": 3}}]}], "has_more": False}):
            row, _ = read("openai_api", first, response)
            self.assertEqual(row["state"], "unavailable")
            self.assertEqual(row["metrics"], {})
            self.assertIsNone(row["fetched_at"])

    def test_failed_access_isolated_without_error_bodies(self):
        for code, state in ((401, "unauthorized"), (403, "unauthorized"), (429, "rate_limited"), (503, "unavailable")):
            error = HTTPError("https://provider.test", code, TOKEN, {"Retry-After": "21"}, io.BytesIO(TOKEN.encode()))
            opener = FixtureOpener(error, {"data": {"total_credits": 1, "total_usage": 0}})
            rows = source.collect(NOW, env={k: TOKEN for k in source.KEYS.values()}, opener=opener,
                                  providers=["elevenlabs", "openrouter"])
            self.assertEqual(rows["elevenlabs"]["state"], state)
            self.assertEqual(rows["openrouter"]["state"], "fresh")
            self.assertNotIn(TOKEN, json.dumps(rows))
            self.assertEqual(rows["elevenlabs"].get("retry_after_s"), 21 if code == 429 else None)
