"""Opt-in read-only billing sources; no credentials or raw provider replies reach the panel."""
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from paths import DEMO, FIXTURES, STATE

CHECKS_PATH = FIXTURES / "demo-service-observations.json" if DEMO else STATE / "service-observations.json"
GB_PER_UNIT = {
    "b": Decimal("1e-9"), "byte": Decimal("1e-9"), "bytes": Decimal("1e-9"),
    "kb": Decimal("1e-6"), "mb": Decimal(".001"), "gb": Decimal(1),
    "gigabyte": Decimal(1), "gigabytes": Decimal(1), "tb": Decimal(1000),
    "kib": Decimal(1024) / 10**9, "mib": Decimal(1024**2) / 10**9,
    "gib": Decimal(1024**3) / 10**9, "tib": Decimal(1024**4) / 10**9,
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def empty(provider, state, **metadata):
    return dict(state=state, observed_at=None, fetched_at=None, metrics={},
                unit="minutes" if provider == "github" else "GB", **metadata)


def cached_check(provider, scope):
    result = empty(provider, "unconfigured")
    try:
        record = json.loads(CHECKS_PATH.read_text())[provider]
        if scope and scope not in (record["account"], record.get("scope_id")):
            return result
        state = {"permission_required": "unauthorized", "billing_report_unavailable": "unavailable"}[record["status"]]
        return empty(provider, state, scope=record["account"], reason=record["status"],
                     checked_at=int(datetime.fromisoformat(record["checked_at"]).timestamp()))
    except (OSError, ValueError, TypeError, KeyError):
        return result


def number(value):
    out = Decimal(str(value))
    if not out.is_finite():
        raise ValueError("nonfinite number")
    return out


def retry_seconds(headers, now):
    raw = headers.get("Retry-After", "").strip()
    if raw.isdigit():
        return int(raw)
    if raw:
        try:
            return max(0, int(parsedate_to_datetime(raw).timestamp() - now))
        except (TypeError, ValueError, OverflowError):
            pass
    if headers.get("X-RateLimit-Remaining") == "0":
        reset = headers.get("X-RateLimit-Reset", "")
        if reset.isdigit():
            return max(0, int(reset) - now)
    return None


def github_metrics(scope, org, now, fetch):
    today = datetime.fromtimestamp(now, timezone.utc)
    start = today.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + timedelta(days=32)).replace(day=1)
    path = f"/{'organizations' if org else 'users'}/{scope}/settings/billing/usage"
    filters = urlencode({"year": start.year, "month": start.month})
    url = f"https://api.github.com{path}?{filters}"
    seen_urls = set()
    count, minutes, net, has_cost = 0, Decimal(0), Decimal(0), True
    month = start.strftime("%Y-%m")
    while url:
        u = urlsplit(url)
        if (u.scheme != "https" or u.netloc != "api.github.com" or u.path != path
                or url in seen_urls or len(seen_urls) >= 100):
            raise ValueError("invalid pagination link")
        seen_urls.add(url)
        with fetch(url, "application/vnd.github+json") as response:
            body = response.read(8*1024*1024+1)
            if len(body) > 8*1024*1024:
                raise ValueError("report too large")
            items = json.loads(body)["usageItems"]
            if not isinstance(items, list):
                raise ValueError("invalid report")
            for row in items:
                if row["product"].lower() != "actions" or row["unitType"].lower() not in ("minute", "minutes"):
                    continue
                if row.get("date", "")[:7] != month:
                    raise ValueError("out-of-period Actions row")
                minutes += number(row["quantity"])
                count += 1
                if row.get("netAmount") is None:
                    has_cost = False
                else:
                    net += number(row["netAmount"])
            more = re.search(r'<([^>]*)>\s*;\s*rel="next"', response.headers.get("Link", ""))
            url = more.group(1) if more else None
    if not count:
        return {}, None
    return {"used_minutes": float(minutes), "net_cost_usd": float(net) if has_cost else None,
            "period_start": int(start.timestamp()), "period_end": int(end.timestamp())}, now


def vercel_metrics(team, sku, now, fetch):
    end = datetime.fromtimestamp(now, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = end.replace(day=1)
    if start == end:
        return {}, None
    params = urlencode({"teamId": team, "from": start.isoformat(), "to": end.isoformat()})
    total, last_report = Decimal(0), None
    with fetch("https://api.vercel.com/v1/billing/charges?" + params, "application/x-ndjson") as response:
        # FOCUS is a streamed JSONL report, not a paginated JSON document.
        for line in response:
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("ChargeCategory") != "Usage" or row.get("SubAccountId") != team:
                continue
            matches = row.get("SkuId") == sku if sku else row.get("ServiceName", "").strip().lower() == "fast data transfer"
            if not matches:
                continue
            factor = GB_PER_UNIT.get(row["ConsumedUnit"].strip().lower())
            if factor is None:
                raise ValueError("unsupported transfer unit")
            day_start = datetime.fromisoformat(row["ChargePeriodStart"].replace("Z", "+00:00"))
            day_end = datetime.fromisoformat(row["ChargePeriodEnd"].replace("Z", "+00:00"))
            if not start <= day_start < day_end <= end:
                raise ValueError("out-of-period FOCUS row")
            total += number(row["ConsumedQuantity"]) * factor
            measured = int(day_end.timestamp())
            last_report = max(measured, last_report or measured)
    if last_report is None:
        return {}, None
    return {"transfer_gb": float(total), "period_start": int(start.timestamp()),
            "period_end": int(end.timestamp())}, last_report


def collect_hosting(provider, now=None, *, env=None, open_=None):
    """Read one explicitly scoped account. A known status may be available without a token."""
    if provider not in ("github", "vercel"):
        raise ValueError("unsupported hosting provider")
    now = int(time.time() if now is None else now)
    env = os.environ if env is None else env
    org = env.get("PANEL_GITHUB_ORG")
    user = env.get("PANEL_GITHUB_USER")
    scope = (org or user) if provider == "github" else env.get("PANEL_VERCEL_TEAM_ID")
    key = env.get("PANEL_" + provider.upper() + "_TOKEN")
    if not key:
        return cached_check(provider, scope)
    if not scope or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", scope) or (provider == "github" and user and org):
        return empty(provider, "unconfigured", reason="choose_one_scope")

    opener = open_ or build_opener(NoRedirect()).open

    def fetch(url, accept):
        headers = {"Authorization": "Bearer " + key, "Accept": accept, "User-Agent": "7B-usage/1"}
        if provider == "github":
            headers["X-GitHub-Api-Version"] = "2026-03-10"
        return opener(Request(url, headers=headers), timeout=8)

    try:
        if provider == "github":
            metrics, observed = github_metrics(scope, org, now, fetch)
        else:
            metrics, observed = vercel_metrics(scope, env.get("PANEL_VERCEL_TRANSFER_SKU"), now, fetch)
        if not metrics:
            return empty(provider, "unavailable", checked_at=now, scope=scope, reason="no_matching_usage_rows")
        return dict(state="fresh", observed_at=observed, fetched_at=now, scope=scope,
                    metrics=metrics, unit="minutes" if provider == "github" else "GB")
    except HTTPError as exc:
        with exc:
            retry = retry_seconds(exc.headers, now)
            if exc.code == 429 or (exc.code == 403 and retry is not None):
                return empty(provider, "rate_limited", retry_after_s=retry, scope=scope)
            if exc.code in (401, 403):
                return empty(provider, "unauthorized", reason="permission_required")
            if exc.code == 404:
                body = exc.read(4096).lower()
                reason = "plan_not_found" if b"plan not found" in body else "report_not_found"
                return empty(provider, "unavailable", reason=reason, checked_at=now)
        return empty(provider, "unavailable", reason="provider_error", scope=scope)
    except (OSError, URLError, TypeError, KeyError, ValueError, InvalidOperation, AttributeError, OverflowError):
        return empty(provider, "unavailable", reason="read_failed", scope=scope)
