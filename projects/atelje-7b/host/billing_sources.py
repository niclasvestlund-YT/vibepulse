"""Read-only Mac collectors. Returned records contain only normalized panel data."""
import argparse
import json
import math
import os
import time
from datetime import datetime, timezone
from decimal import Decimal, DecimalException
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


KEYS = {
    "elevenlabs": "ELEVENLABS_API_KEY",
    "openrouter": "OPENROUTER_MANAGEMENT_KEY",
    "anthropic_api": "ANTHROPIC_ADMIN_API_KEY",
    "openai_api": "OPENAI_ADMIN_KEY",
}
MAX_BODY = 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def read_json(opener, url, headers=None):
    request = Request(url, headers={"Accept": "application/json", **(headers or {})})
    with opener.open(request, timeout=6) as response:
        body = response.read(MAX_BODY + 1)
    if len(body) > MAX_BODY:
        raise ValueError("oversized response")
    data = json.loads(body, parse_float=Decimal)
    if not isinstance(data, dict):
        raise ValueError("expected object")
    return data


def number(value, *, decimal_string=False):
    if type(value) not in (int, Decimal) and not (decimal_string and isinstance(value, str)):
        raise ValueError("invalid amount")
    value = Decimal(value)
    if not value.is_finite() or abs(value) > Decimal("1e15"):
        raise ValueError("invalid amount")
    return value


def count(value):
    if type(value) is not int or not 0 <= value < 2 ** 53:
        raise ValueError("invalid count")
    return value


def utc_string(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def report_stamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timezone missing")
    return int(parsed.timestamp())


def pages(opener, endpoint, headers, params):
    cursors = set()
    while True:
        page = read_json(opener, endpoint + "?" + urlencode(params, doseq=True), headers)
        if not isinstance(page["data"], list) or type(page["has_more"]) is not bool:
            raise ValueError("invalid report")
        yield page
        if not page["has_more"]:
            return
        cursor = page["next_page"]
        if not isinstance(cursor, str) or not 0 < len(cursor) <= 2048 or cursor in cursors or len(cursors) >= 15:
            raise ValueError("invalid pagination")
        cursors.add(cursor)
        params["page"] = cursor


def amount_usd(money, field, *, cents=False):
    if money["currency"].lower() != "usd":
        raise ValueError("unexpected currency")
    value = number(money[field], decimal_string=cents)
    return value / 100 if cents else value


def report_cost(provider, token, now, opener):
    start = int(datetime.fromtimestamp(now, timezone.utc).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
    anthropic = provider == "anthropic_api"
    if anthropic:
        end = now - now % 3600
        endpoint = "https://api.anthropic.com/v1/organizations/analytics/cost"
        headers = {"x-api-key": token, "anthropic-version": "2026-10-21",
                   "anthropic-beta": "analytics-usage-cost-2026-08-24"}
        params = {"starting_at": utc_string(start), "ending_at": utc_string(end),
                  "products[]": ["messages_api", "message_batches_api", "managed_agents_api"]}
    else:
        end = now
        endpoint = "https://api.openai.com/v1/organization/costs"
        headers = {"Authorization": "Bearer " + token}
        params = {"start_time": start, "end_time": end, "bucket_width": "1d", "limit": 31}
    if start == end:
        raise ValueError("empty reporting interval")

    total, count_rows = Decimal(0), 0
    observed = None
    for page in pages(opener, endpoint, headers, params):
        if anthropic:
            stamp = report_stamp(page["data_refreshed_at"])
            if stamp < start or stamp > now + 60 or (observed is not None and stamp != observed):
                raise ValueError("invalid report freshness")
            observed = stamp
            for row in page["data"]:
                total += amount_usd(row["cost"], "amount", cents=True)
                count_rows += 1
        else:
            for bucket in page["data"]:
                if not isinstance(bucket["results"], list):
                    raise ValueError("invalid cost bucket")
                for item in bucket["results"]:
                    total += amount_usd(item["amount"], "value")
                    count_rows += 1
    if not count_rows:
        raise ValueError("no cost reading")
    return {"spend": float(total), "period_start": start, "period_end": end}, observed or now


def read_source(provider, token, port, now, opener):
    if provider == "elevenlabs":
        sub = read_json(opener, "https://api.elevenlabs.io/v1/user/subscription", {"xi-api-key": token})
        used, limit = count(sub["character_count"]), count(sub["character_limit"])
        reset = sub.get("next_character_count_reset_unix")
        return {"used": used, "limit": limit, "remaining": max(0, limit-used),
                "reset_at": None if reset is None else count(reset)}, now
    if provider == "openrouter":
        if port:
            port = int(port)
            if not 1 <= port <= 65535:
                raise ValueError("invalid local port")
            snap = read_json(opener, f"http://127.0.0.1:{port}/api/openpulse")
            if (snap.get("schema") != 1 or snap.get("demo") is not False or snap.get("currency") != "USD"
                    or snap.get("accountEnabled") is not True or snap.get("accountState") != "fresh"):
                raise ValueError("no current account reading")
            age = number(snap["accountAgeSeconds"])
            if not 0 <= age < 180:
                raise ValueError("old account reading")
            return {"balance": float(number(snap["accountBalance"]))}, now - math.ceil(age)
        data = read_json(opener, "https://openrouter.ai/api/v1/credits", {"Authorization": "Bearer " + token})["data"]
        bought, used = number(data["total_credits"]), number(data["total_usage"])
        if bought < 0 or used < 0:
            raise ValueError("invalid credit totals")
        return {"purchased": float(bought), "used": float(used), "balance": float(bought-used)}, now
    return report_cost(provider, token, now, opener)


def collect(now=None, *, env=None, opener=None, providers=None):
    """Read just selected services. Failures have no observation, partial totals or raw errors."""
    now = int(time.time() if now is None else now)
    env = os.environ if env is None else env
    opener = opener or build_opener(NoRedirect())
    records = {}
    for provider in (KEYS if providers is None else providers):
        token = env.get(KEYS[provider])
        port = env.get("OPENPULSE_PORT") if provider == "openrouter" else None
        row = {"state": "unconfigured", "unit": "characters" if provider == "elevenlabs" else "USD",
               "metrics": {}, "fetched_at": None, "observed_at": None}
        records[provider] = row
        if not token and not port:
            continue
        row["checked_at"] = now
        try:
            metrics, observed = read_source(provider, token, port, now, opener)
        except HTTPError as exc:
            with exc:
                row["state"] = {401: "unauthorized", 403: "unauthorized", 429: "rate_limited"}.get(exc.code, "unavailable")
                retry = exc.headers.get("Retry-After", "")
                if exc.code == 429 and retry.isdigit() and len(retry) < 10:
                    row["retry_after_s"] = int(retry)
        except (OSError, HTTPException, ValueError, TypeError, AttributeError, KeyError, OverflowError, DecimalException):
            row["state"] = "unavailable"
        else:
            row.update(state="fresh", metrics=metrics, fetched_at=now, observed_at=observed)
            if port:
                row["source"] = "OpenPulse"
    return records


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--providers", choices=KEYS, nargs="+")
    print(json.dumps(collect(providers=parser.parse_args().providers), indent=2, allow_nan=False))
