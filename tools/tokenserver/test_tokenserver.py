import contextlib
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
import http.client
import io
import inspect
import json
import logging
import multiprocessing
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock
import os

from tools.tokenserver import codex_usage, tokenserver
from tools.tokenserver.max_tracker import MaxTrackerStore
from tools.tokenserver.quota_cache import CachedQuota, QuotaCache
from tools.tokenserver.usage_history import Forecast, UsageHistory
from tools.tokenserver.vibepulse_config import (
    VibePulseConfig,
    load_config,
    save_config,
)


def setUpModule():
    # A bridge installed on the developer's own machine must never leak
    # into the snapshot assertions below: point the reader at a file that
    # does not exist unless a test says otherwise.
    tokenserver._claude_statusline_path_override = (
        Path(tempfile.gettempdir()) / "vibepulse-no-statusline-sample.json")


def tearDownModule():
    tokenserver._claude_statusline_path_override = None


class StubHistory:
    def __init__(self, forecasts=None):
        self.forecasts = forecasts or {}
        self.record_calls = []

    def record(self, provider, window, pct, reset_at, at=None):
        self.record_calls.append(
            (provider, window, pct, reset_at, at))
        return True

    def record_many(self, samples, at=None):
        for provider, window, pct, reset_at in samples:
            self.record(provider, window, pct, reset_at, at=at)
        return len(self.record_calls)

    def delta_since(self, provider, window, since, reset_at, now=None):
        return None

    def forecast(self, provider, window, reset_at, now=None):
        return self.forecasts.get(provider, Forecast(state="unavailable"))


class _FakeUsageResponse:
    """The smallest possible urlopen answer: a context manager with a read()."""

    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self):
        return json.dumps(self._payload).encode()


class ClaudePlanUsageFallbackTests(unittest.TestCase):
    NOW = 1_800_000_000

    def _write(self, root, *, timestamp_ms=None, fh=7, sd=14,
               version=2):
        path = Path(root) / "plan-usage-history.json"
        path.write_text(json.dumps({
            "version": version,
            "samples": [{
                "t": (int(self.NOW * 1000) if timestamp_ms is None
                      else timestamp_ms),
                "org": "bounded-local-org-id",
                "u": {"fh": fh, "sd": sd},
            }],
        }), encoding="utf-8")
        return path

    def test_reads_fresh_bounded_percentages_without_exposing_org(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            parsed = tokenserver._read_claude_plan_usage(
                self._write(temp_dir), now_ts=self.NOW)

        self.assertEqual(parsed, {
            "session_pct": 7.0,
            "week_pct": 14.0,
            "observed_at": self.NOW,
        })
        self.assertNotIn("org", parsed)

    def test_rejects_stale_future_malformed_and_out_of_range_samples(self):
        cases = (
            ("stale", {"timestamp_ms": int(
                (self.NOW - tokenserver.CLAUDE_PLAN_USAGE_FRESH_S - 1)
                * 1000)}),
            ("future", {"timestamp_ms": int((self.NOW + 61) * 1000)}),
            ("bad-version", {"version": 3}),
            ("bad-five-hour", {"fh": -1}),
            ("bad-week", {"sd": 101}),
        )
        for name, kwargs in cases:
            with self.subTest(name=name), \
                    tempfile.TemporaryDirectory() as temp_dir:
                parsed = tokenserver._read_claude_plan_usage(
                    self._write(temp_dir, **kwargs), now_ts=self.NOW)
                self.assertIsNone(parsed)

    def test_windows_path_uses_roaming_application_data(self):
        with mock.patch.object(tokenserver, "_IS_WINDOWS", True), \
                mock.patch.dict(os.environ, {"APPDATA": r"C:\Users\n\AppData\Roaming"}):
            path = tokenserver._claude_plan_usage_path()

        self.assertEqual(
            path,
            Path(r"C:\Users\n\AppData\Roaming") / "Claude" /
            "plan-usage-history.json")

    def test_fresh_local_week_reuses_authenticated_reset_and_becomes_live(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = QuotaCache(Path(temp_dir) / "quota.json",
                               now=lambda: self.NOW)
            cache.put(CachedQuota(
                provider="claude", scope="general_weekly",
                identity="opaque-cache-identity", pct=13,
                reset_at=self.NOW + 3600, observed_at=self.NOW - 300))
            merged = tokenserver._merge_claude_plan_usage(
                {}, cache, self.NOW, path=self._write(temp_dir))

        self.assertEqual(merged["weekPct"], 14.0)
        self.assertEqual(merged["weekResetAt"], self.NOW + 3600)
        self.assertEqual(merged["weekObservedAt"], self.NOW)
        self.assertEqual(merged["weekIdentity"], "opaque-cache-identity")
        self.assertNotIn("modelPct", merged)
        self.assertEqual(tokenserver._claude_plan_usage_status,
                         "fresh_applied")

    def test_newer_oauth_observation_wins_over_local_file(self):
        oauth = {
            "weekPct": 15.0,
            "weekObservedAt": self.NOW + 1,
            "modelPct": 10.0,
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            merged = tokenserver._merge_claude_plan_usage(
                oauth, mock.Mock(), self.NOW,
                path=self._write(temp_dir))

        self.assertIs(merged, oauth)
        self.assertEqual(tokenserver._claude_plan_usage_status,
                         "oauth_newer")

    def test_fresh_file_without_authenticated_reset_does_not_invent_one(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = QuotaCache(Path(temp_dir) / "quota.json",
                               now=lambda: self.NOW)
            merged = tokenserver._merge_claude_plan_usage(
                {}, cache, self.NOW, path=self._write(temp_dir))

        self.assertEqual(merged, {})
        self.assertEqual(tokenserver._claude_plan_usage_status,
                         "fresh_without_reset")


class ClaudeStatuslineBridgeTests(unittest.TestCase):
    """The statusLine sample as a quota source: read, arbitrated per
    window against the probe and the cache, and only while fresh."""

    NOW = 1_800_000_000
    IDENTITY = None  # filled in setUp: the general-week identity

    def setUp(self):
        self.IDENTITY = tokenserver._quota_identity("claude", "general_weekly")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.path = self.dir / "claude-statusline-quota.json"
        saved = (tokenserver._claude_statusline_status,
                 tokenserver._claude_statusline_logged,
                 tokenserver._claude_statusline_view,
                 tokenserver._claude_statusline_bridged)

        def restore():
            (tokenserver._claude_statusline_status,
             tokenserver._claude_statusline_logged,
             tokenserver._claude_statusline_view,
             tokenserver._claude_statusline_bridged) = saved
        self.addCleanup(restore)
        tokenserver._claude_statusline_logged = None
        tokenserver._claude_statusline_bridged = False

    def write(self, *, five=None, week=None, seen_ago=10, at_ago=None,
              version="2.1.0"):
        at_ago = seen_ago if at_ago is None else at_ago
        entry = {"claude_code_version": version}
        if five is not None:
            pct, reset = five
            entry["five_hour"] = {"pct": pct, "resets_at": reset,
                                  "at": self.NOW - at_ago,
                                  "seen": self.NOW - seen_ago}
        if week is not None:
            pct, reset = week
            entry["seven_day"] = {"pct": pct, "resets_at": reset,
                                  "at": self.NOW - at_ago,
                                  "seen": self.NOW - seen_ago}
        self.path.write_text(json.dumps(
            {"v": 1, "accounts": {"single": entry}}), encoding="utf-8")

    def cache(self, pct=None, reset=None):
        cache = QuotaCache(self.dir / "quota.json", now=lambda: self.NOW)
        if pct is not None:
            cache.put(CachedQuota(
                provider="claude", scope="general_weekly",
                identity=self.IDENTITY, pct=pct, reset_at=reset,
                observed_at=self.NOW - 600))
        return cache

    def merge(self, claude, cache=None):
        return tokenserver._merge_claude_statusline(
            claude, self.cache() if cache is None else cache, self.NOW,
            path=self.path)

    # -- reading ---------------------------------------------------------

    def test_status_words_and_one_log_line_per_transition(self):
        with self.assertLogs("tokenserver", level="INFO") as captured:
            self.assertIsNone(tokenserver._read_claude_statusline(
                self.path, now_ts=self.NOW))
            self.assertEqual(tokenserver._claude_statusline_status,
                             "not_installed")
            (self.dir / "claude-statusline-bridge.json").write_text("{}")
            tokenserver._read_claude_statusline(self.path, now_ts=self.NOW)
            self.assertEqual(tokenserver._claude_statusline_status, "missing")
            self.path.write_text("{oops")
            tokenserver._read_claude_statusline(self.path, now_ts=self.NOW)
            self.assertEqual(tokenserver._claude_statusline_status, "invalid")
            self.assertEqual(self.path.read_text(), "{oops")  # not quarantined
            self.write(five=(42.0, self.NOW + 3600), seen_ago=5)
            summary = tokenserver._read_claude_statusline(
                self.path, now_ts=self.NOW)
            self.assertEqual(tokenserver._claude_statusline_status, "fresh")
            self.assertEqual(summary["windows"]["five_hour"]["pct"], 42.0)
            self.assertEqual(tokenserver._claude_statusline_view, {
                "status": "fresh", "ageS": 5, "claudeCodeVersion": "2.1.0",
                "claudeCodeActive": True, "sessionMissing": False,
                "weekMissing": True})
            # The same file, read again: same status, no new log line.
            tokenserver._read_claude_statusline(self.path, now_ts=self.NOW)
            self.write(five=(42.0, self.NOW + 3600),
                       seen_ago=tokenserver.STATUSLINE_FRESH_S + 1)
            tokenserver._read_claude_statusline(self.path, now_ts=self.NOW)
            self.assertEqual(tokenserver._claude_statusline_status, "stale")
            self.write(five=(42.0, self.NOW - 1))
            self.assertIsNone(tokenserver._read_claude_statusline(
                self.path, now_ts=self.NOW))
            self.assertEqual(tokenserver._claude_statusline_status, "empty")
        lines = [line for line in captured.output
                 if "claude-statusline:" in line]
        self.assertEqual([line.split("claude-statusline: ")[1]
                          for line in lines], [
            "start -> not_installed", "not_installed -> missing",
            "missing -> invalid", "invalid -> fresh", "fresh -> stale",
            "stale -> empty"])

    # -- arbitration -----------------------------------------------------

    def test_fresh_sample_stands_in_for_an_absent_probe(self):
        self.write(five=(42.0, self.NOW + 3600),
                   week=(12.5, self.NOW + 86400), at_ago=30)
        merged = self.merge({})
        self.assertEqual(merged["sessionPct"], 42.0)
        self.assertEqual(merged["sessionResetAt"], self.NOW + 3600)
        self.assertEqual(merged["sessionSource"], "statusline")
        self.assertEqual(merged["weekPct"], 12.5)
        self.assertEqual(merged["weekResetAt"], self.NOW + 86400)
        self.assertEqual(merged["weekResetMin"], 1440)
        self.assertEqual(merged["weekObservedAt"], self.NOW - 30)
        self.assertEqual(merged["weekIdentity"], self.IDENTITY)
        self.assertEqual(merged["weekSource"], "statusline")
        self.assertTrue(tokenserver._claude_statusline_bridged)

    def test_stale_sample_is_a_floor_but_never_bridged(self):
        # Codex P1 on #116: within a window usage only accumulates, so a
        # stored 60 % beats a lagging probe's 40 % for the same reset even
        # after Claude Code has gone quiet; only the probe cadence needs
        # freshness.
        self.write(five=(60.0, self.NOW + 3600),
                   week=(12.5, self.NOW + 86400),
                   seen_ago=tokenserver.STATUSLINE_FRESH_S + 1)
        probe = {"sessionPct": 40.0, "sessionResetAt": self.NOW + 3600}
        merged = self.merge(probe)
        # The week is a floor, flagged stale; the session has no stale
        # flag on the wire, so a live probe reading of the window wins.
        self.assertEqual(merged["sessionPct"], 40.0)
        self.assertNotIn("sessionLive", merged)
        self.assertEqual(merged["weekPct"], 12.5)
        self.assertIs(merged["weekStaleFloor"], True)
        self.assertFalse(tokenserver._claude_statusline_bridged)
        # Without a probe reading the stale session floor is carried but
        # marked not live (the snapshot withholds it).
        merged = self.merge({})
        self.assertEqual(merged["sessionPct"], 60.0)
        self.assertIs(merged["sessionLive"], False)
        self.write(five=(60.0, self.NOW + 3600), week=(12.5, self.NOW + 86400))
        fresh = self.merge(probe)
        self.assertIs(fresh["sessionLive"], True)
        self.assertIs(fresh["weekStaleFloor"], False)
        # A newer probe window still wins over the stale floor.
        probe = {"sessionPct": 1.0, "sessionResetAt": self.NOW + 7200}
        self.assertEqual(self.merge(probe)["sessionPct"], 1.0)
        self.path.unlink()
        self.assertIs(self.merge(probe), probe)

    def test_freshness_is_judged_per_window(self):
        # Codex P2 on #116: a payload that keeps reporting only one window
        # leaves the other's ``seen`` behind; the old one must not ride the
        # new one's freshness into the probe back-off.
        five = {"pct": 42.0, "resets_at": self.NOW + 3600,
                "at": self.NOW - 5, "seen": self.NOW - 5}
        week = {"pct": 12.5, "resets_at": self.NOW + 86400,
                "at": self.NOW - 7200, "seen": self.NOW - 7200}
        self.path.write_text(json.dumps({"v": 1, "accounts": {"single": {
            "five_hour": five, "seven_day": week}}}), encoding="utf-8")
        merged = self.merge({})
        self.assertEqual(merged["sessionPct"], 42.0)
        self.assertEqual(merged["weekPct"], 12.5)  # still a floor
        self.assertFalse(tokenserver._claude_statusline_bridged)
        self.assertEqual(tokenserver._claude_statusline_status, "fresh")

    def test_later_reset_wins_and_same_reset_higher_figure_wins(self):
        probe = {"sessionPct": 50.0, "sessionResetAt": self.NOW + 3600,
                 "weekPct": 20.0, "weekResetAt": self.NOW + 86400,
                 "weekObservedAt": self.NOW - 100,
                 "weekIdentity": self.IDENTITY}
        # Older session window, lower week figure: the probe stands.
        self.write(five=(90.0, self.NOW + 1800),
                   week=(19.0, self.NOW + 86400))
        merged = self.merge(probe)
        self.assertEqual(merged["sessionPct"], 50.0)
        self.assertEqual(merged["weekPct"], 20.0)
        self.assertNotIn("weekSource", merged)
        self.assertFalse(tokenserver._claude_statusline_bridged)
        # Same session reset, higher figure; newer week window.
        self.write(five=(51.0, self.NOW + 3600),
                   week=(1.0, self.NOW + 7 * 86400))
        merged = self.merge(probe)
        self.assertEqual(merged["sessionPct"], 51.0)
        self.assertEqual(merged["weekPct"], 1.0)
        self.assertEqual(merged["weekResetAt"], self.NOW + 7 * 86400)
        self.assertTrue(tokenserver._claude_statusline_bridged)
        # A tie keeps the probe's reading but still counts as covered.
        self.write(five=(50.0, self.NOW + 3600),
                   week=(20.0, self.NOW + 86400))
        merged = self.merge(probe)
        self.assertNotIn("sessionSource", merged)
        self.assertNotIn("weekSource", merged)
        self.assertTrue(tokenserver._claude_statusline_bridged)

    def test_cache_that_knows_the_week_better_keeps_the_bridge_out(self):
        self.write(week=(12.0, self.NOW + 86400))
        merged = self.merge({}, self.cache(pct=13.0, reset=self.NOW + 86400))
        self.assertNotIn("weekPct", merged)
        merged = self.merge({}, self.cache(pct=1.0, reset=self.NOW + 2 * 86400))
        self.assertNotIn("weekPct", merged)
        merged = self.merge({}, self.cache(pct=11.0, reset=self.NOW + 86400))
        self.assertEqual(merged["weekPct"], 12.0)
        # The bridge's own earlier sample, persisted, must not make the
        # next poll stale: an equal reading is still live.
        merged = self.merge({}, self.cache(pct=12.0, reset=self.NOW + 86400))
        self.assertEqual(merged["weekPct"], 12.0)
        self.assertFalse(tokenserver._claude_statusline_bridged)

    def test_model_week_is_never_touched(self):
        self.write(five=(42.0, self.NOW + 3600), week=(12.5, self.NOW + 86400))
        probe = {"modelPct": 70.0, "modelResetAt": self.NOW + 86400,
                 "modelObservedAt": self.NOW, "modelIdentity": "m"}
        merged = self.merge(probe)
        for key in probe:
            self.assertEqual(merged[key], probe[key])

    def test_probe_slows_down_only_while_bridged_and_healthy(self):
        with mock.patch.object(tokenserver, "_probe_failure_streak", 0):
            with mock.patch.object(tokenserver, "_claude_statusline_bridged",
                                   True), \
                    mock.patch.object(tokenserver, "_probe_status",
                                      "usage_http_200 + ok"):
                self.assertEqual(tokenserver._probe_interval_s(),
                                 tokenserver.PROBE_WHEN_BRIDGED_S)
            with mock.patch.object(tokenserver, "_claude_statusline_bridged",
                                   True), \
                    mock.patch.object(tokenserver, "_probe_status",
                                      "usage_request_failed: TimeoutError"):
                self.assertEqual(tokenserver._probe_interval_s(), 240)
            with mock.patch.object(tokenserver, "_claude_statusline_bridged",
                                   True), \
                    mock.patch.object(tokenserver, "_probe_status",
                                      "token_expired_18:15"):
                self.assertEqual(tokenserver._probe_interval_s(), 15.0)
            with mock.patch.object(tokenserver, "_claude_statusline_bridged",
                                   False), \
                    mock.patch.object(tokenserver, "_probe_status",
                                      "usage_http_200 + ok"):
                self.assertEqual(tokenserver._probe_interval_s(), 240)

    def test_bridged_requires_the_bridge_figure_to_cover_the_probe(self):
        # Codex on #116: a fresh replay LOWER than the probe for the same
        # reset is older by the arbitration's own rule and must not slow
        # the probe; equal or higher may.
        probe = {"sessionPct": 50.0, "sessionResetAt": self.NOW + 3600,
                 "weekPct": 20.0, "weekResetAt": self.NOW + 86400,
                 "weekObservedAt": self.NOW - 100,
                 "weekIdentity": self.IDENTITY}
        self.write(five=(49.0, self.NOW + 3600), week=(20.0, self.NOW + 86400))
        self.merge(probe)
        self.assertFalse(tokenserver._claude_statusline_bridged)
        self.write(five=(50.0, self.NOW + 3600), week=(19.0, self.NOW + 86400))
        self.merge(probe)
        self.assertFalse(tokenserver._claude_statusline_bridged)
        self.write(five=(50.0, self.NOW + 3600), week=(20.0, self.NOW + 86400))
        self.merge(probe)
        self.assertTrue(tokenserver._claude_statusline_bridged)
        self.write(five=(1.0, self.NOW + 7200), week=(21.0, self.NOW + 86400))
        self.merge(probe)
        self.assertTrue(tokenserver._claude_statusline_bridged)

    def test_live_reading_below_the_cache_is_logged_once_as_obs39_evidence(self):
        cache = self.cache(pct=60.0, reset=self.NOW + 86400)
        source = {"weekPct": 40.0, "weekResetAt": self.NOW + 86400,
                  "weekObservedAt": self.NOW, "weekIdentity": self.IDENTITY}
        with mock.patch.dict(tokenserver._quota_regressions, clear=True):
            with self.assertLogs("tokenserver", level="WARNING") as captured:
                resolved = tokenserver._resolve_weekly_quota(
                    source, "claude", "general_weekly", "week", cache,
                    self.NOW)
                # The same window again: no second line.
                tokenserver._resolve_weekly_quota(
                    source, "claude", "general_weekly", "week", cache,
                    self.NOW + 30)
            self.assertEqual(len([line for line in captured.output
                                  if "OBS-39" in line]), 1)
            # The live reading still wins, as before.
            self.assertEqual(resolved["pct"], 40.0)
            self.assertTrue(resolved["live"])
            view = tokenserver._quota_regressions_view(now_ts=self.NOW)
            self.assertEqual(view[0]["livePct"], 40.0)
            self.assertEqual(view[0]["cachedPct"], 60.0)
            self.assertEqual(view[0]["scope"], "general_weekly")
            # Read after the window reset: pruned, not served forever.
            self.assertEqual(tokenserver._quota_regressions_view(
                now_ts=self.NOW + 86400), [])
            # A higher live reading is not a regression.
            with self.assertNoLogs("tokenserver", level="WARNING"):
                tokenserver._resolve_weekly_quota(
                    dict(source, weekPct=61.0), "claude", "general_weekly",
                    "week", cache, self.NOW)

    def test_session_floor_survives_a_restart_through_the_cache(self):
        # OBS-40: a cached session for the same, unexpired reset lifts a
        # lagging live reading; a higher live reading is persisted; a
        # cached session for another reset is ignored and never served.
        reset = self.NOW + 3600
        session_cache = QuotaCache(self.dir / "quota.json",
                                   now=lambda: self.NOW)
        session_cache.put(CachedQuota(
            provider="claude", scope="general_session",
            identity=tokenserver._quota_identity("claude", "general_session"),
            pct=60.0, reset_at=reset, observed_at=self.NOW - 600))
        with mock.patch.object(self, "cache", return_value=session_cache):
            store = mock.Mock()
            history = StubHistory()
            snapshot, persisted = self._snapshot(
                claude={"sessionPct": 40.0, "sessionResetAt": reset},
                store=store, history=history)
            self.assertEqual(snapshot["claudeSessionPct"], 60.0)
            self.assertEqual([r.scope for r in persisted], [])
            # The lifted floor is the cache's figure: shown, not rolled up.
            store.observe_quota.assert_not_called()
            self.assertEqual([c for c in history.record_calls
                              if c[:2] == ("claude", "session")], [])
            snapshot, persisted = self._snapshot(
                claude={"sessionPct": 70.0, "sessionResetAt": reset})
            self.assertEqual(snapshot["claudeSessionPct"], 70.0)
            self.assertEqual([(r.scope, r.pct, r.reset_at)
                              for r in persisted],
                             [("general_session", 70.0, reset)])
            # An unchanged reading is not restamped: no cache rewrite.
            session_cache.put(CachedQuota(
                provider="claude", scope="general_session",
                identity=tokenserver._quota_identity(
                    "claude", "general_session"),
                pct=70.0, reset_at=reset, observed_at=self.NOW - 30))
            store = mock.Mock()
            snapshot, persisted = self._snapshot(
                claude={"sessionPct": 70.0, "sessionResetAt": reset},
                store=store)
            self.assertEqual(snapshot["claudeSessionPct"], 70.0)
            self.assertEqual([r.scope for r in persisted], [])
            # ... but an equal reading is genuinely live and still observed.
            store.observe_quota.assert_any_call("claude", 300, 70.0, self.NOW)
            # A newer window from the live source is served and persisted.
            snapshot, persisted = self._snapshot(
                claude={"sessionPct": 5.0, "sessionResetAt": reset + 7200})
            self.assertEqual(snapshot["claudeSessionPct"], 5.0)
            self.assertEqual([(r.scope, r.reset_at) for r in persisted],
                             [("general_session", reset + 7200)])
            # ... and once cached, an older window replayed by a source
            # that restarted behind it neither shows nor overwrites it.
            session_cache.put(CachedQuota(
                provider="claude", scope="general_session",
                identity=tokenserver._quota_identity(
                    "claude", "general_session"),
                pct=5.0, reset_at=reset + 7200, observed_at=self.NOW - 10))
            store = mock.Mock()
            history = StubHistory()
            snapshot, persisted = self._snapshot(
                claude={"sessionPct": 90.0, "sessionResetAt": reset},
                store=store, history=history)
            self.assertEqual(snapshot["claudeSessionPct"], 5.0)
            self.assertEqual(snapshot["claudeSessionResetMin"], 180)
            self.assertEqual([r.scope for r in persisted], [])
            # The cache's own window is shown, not re-observed.
            store.observe_quota.assert_not_called()
            self.assertEqual([c for c in history.record_calls
                              if c[:2] == ("claude", "session")], [])
            snapshot, persisted = self._snapshot()
            self.assertIsNone(snapshot["claudeSessionPct"])

    def test_fresh_plan_usage_lifts_the_stale_floor_flag(self):
        usage = self.dir / "plan-usage-history.json"
        usage.write_text(json.dumps({"version": 2, "samples": [{
            "t": int(self.NOW * 1000), "org": "o",
            "u": {"fh": 1, "sd": 13}}]}), encoding="utf-8")
        cache = self.cache(pct=12.0, reset=self.NOW + 86400)
        claude = {"weekPct": 12.0, "weekResetAt": self.NOW + 86400,
                  "weekObservedAt": self.NOW - 7200,
                  "weekIdentity": self.IDENTITY, "weekStaleFloor": True}
        merged = tokenserver._merge_claude_plan_usage(
            claude, cache, self.NOW, path=usage)
        self.assertEqual(merged["weekPct"], 13.0)
        self.assertNotIn("weekStaleFloor", merged)
        # An equal fresh reading is new evidence for the same figure.
        usage.write_text(json.dumps({"version": 2, "samples": [{
            "t": int(self.NOW * 1000), "org": "o",
            "u": {"fh": 1, "sd": 12}}]}), encoding="utf-8")
        merged = tokenserver._merge_claude_plan_usage(
            claude, cache, self.NOW, path=usage)
        self.assertEqual(merged["weekPct"], 12.0)
        self.assertEqual(merged["weekObservedAt"], self.NOW)
        self.assertNotIn("weekStaleFloor", merged)
        self.assertEqual(tokenserver._claude_plan_usage_status,
                         "fresh_applied")
        # Without a stale floor an equal reading is still a replay.
        live = dict(claude, weekStaleFloor=False)
        self.assertIs(tokenserver._merge_claude_plan_usage(
            live, cache, self.NOW, path=usage), live)

    def test_plan_usage_replay_never_lowers_a_same_window_figure(self):
        usage = self.dir / "plan-usage-history.json"
        usage.write_text(json.dumps({"version": 2, "samples": [{
            "t": int(self.NOW * 1000), "org": "o",
            "u": {"fh": 1, "sd": 11}}]}), encoding="utf-8")
        cache = self.cache(pct=11.0, reset=self.NOW + 86400)
        claude = {"weekPct": 12.0, "weekResetAt": self.NOW + 86400,
                  "weekObservedAt": self.NOW - 30,
                  "weekIdentity": self.IDENTITY}
        merged = tokenserver._merge_claude_plan_usage(
            claude, cache, self.NOW, path=usage)
        self.assertIs(merged, claude)
        self.assertEqual(tokenserver._claude_plan_usage_status, "not_higher")

    # -- the snapshot ----------------------------------------------------

    def _snapshot(self, claude=None, store=None, history=None):
        base = {"v": 1, "dayTokens": 0, "dayTokensPerHour": 0,
                "daySessions": 0, "monthTokens": 0,
                "at": "2026-08-07T10:00:00+02:00"}
        persisted = []
        with mock.patch.object(tokenserver, "_compute", return_value=base), \
                mock.patch.object(tokenserver, "get_limits",
                                  return_value=claude or {}), \
                mock.patch.object(tokenserver, "_read_codex_limits",
                                  return_value={}), \
                mock.patch.object(tokenserver, "_claude_statusline_path_override",
                                  self.path), \
                mock.patch.object(tokenserver, "_read_claude_plan_usage",
                                  return_value=None), \
                mock.patch.object(
                    tokenserver, "_persist_quota_records_async",
                    side_effect=lambda cache, records: persisted.extend(
                        r for r in records if r is not None)):
            tokenserver._last_result = tokenserver._compute(Path("/unused"))
            tokenserver._last_computed = time.monotonic()
            snapshot = tokenserver.get_snapshot(
                Path("/unused"), history=history or StubHistory(),
                now_ts=self.NOW, quota_cache=self.cache(),
                max_tracker_store=store)
        return snapshot, persisted

    def test_snapshot_keeps_its_flags_if_another_reader_replaces_view(self):
        self.write(five=(42.0, self.NOW + 3600))
        original = tokenserver._merge_claude_plan_usage

        def swap_view(*args):
            result = original(*args)
            tokenserver._claude_statusline_view = {"status": "missing"}
            return result

        with mock.patch.object(tokenserver, "_merge_claude_plan_usage",
                               side_effect=swap_view):
            snapshot, _ = self._snapshot()
        self.assertTrue(snapshot["claudeCodeActive"])
        self.assertFalse(snapshot["sessionMissing"])
        self.assertTrue(snapshot["weekMissing"])

    def test_snapshot_serves_records_and_tracks_a_fresh_sample(self):
        self.write(five=(42.0, self.NOW + 3600),
                   week=(12.5, self.NOW + 86400), at_ago=30)
        store = mock.Mock()
        history = StubHistory()
        snapshot, persisted = self._snapshot(store=store, history=history)
        self.assertEqual(snapshot["claudeSessionPct"], 42.0)
        self.assertEqual(snapshot["claudeSessionResetMin"], 60)
        self.assertEqual(snapshot["claudeWeekPct"], 12.5)
        self.assertEqual(snapshot["claudeWeekResetMin"], 1440)
        self.assertFalse(snapshot["claudeWeekStale"])
        self.assertEqual(snapshot["claudeWeekObservedAt"], self.NOW - 30)
        self.assertIsNone(snapshot["claudeModelWeekPct"])
        store.observe_quota.assert_any_call("claude", 300, 42.0, self.NOW)
        store.observe_quota.assert_any_call(
            "claude", 10080, 12.5, self.NOW - 30)
        self.assertEqual([r for r in persisted if r.scope == "general_weekly"],
                         [CachedQuota(
                             provider="claude", scope="general_weekly",
                             identity=self.IDENTITY, pct=12.5,
                             reset_at=self.NOW + 86400,
                             observed_at=self.NOW - 30, label=None)])
        self.assertIn(("claude", "session", 42.0, self.NOW + 3600, self.NOW),
                      history.record_calls)
        self.assertIn(("claude", "week", 12.5, self.NOW + 86400, self.NOW),
                      history.record_calls)

    def test_snapshot_serves_a_stale_sample_as_a_floor(self):
        # Codex P1 on #116: shown with the stale flag, never recorded into
        # the cache, Max Tracker or the history as a new measurement.
        self.write(five=(42.0, self.NOW + 3600),
                   week=(12.5, self.NOW + 86400),
                   seen_ago=tokenserver.STATUSLINE_FRESH_S + 1)
        store = mock.Mock()
        history = StubHistory()
        snapshot, persisted = self._snapshot(store=store, history=history)
        self.assertIsNone(snapshot["claudeSessionPct"])  # no stale flag
        self.assertIsNone(snapshot["claudeSessionResetMin"])
        self.assertEqual(snapshot["claudeWeekPct"], 12.5)
        self.assertEqual(snapshot["claudeWeekResetMin"], 1440)
        self.assertTrue(snapshot["claudeWeekStale"])
        self.assertFalse(tokenserver._claude_statusline_bridged)
        store.observe_quota.assert_not_called()
        self.assertEqual(persisted, [])
        self.assertEqual([c for c in history.record_calls
                          if c[0] == "claude"], [])
        # Expired windows are gone for good.
        self.write(five=(42.0, self.NOW - 1), week=(12.5, self.NOW - 1))
        snapshot, persisted = self._snapshot()
        self.assertIsNone(snapshot["claudeSessionPct"])
        self.assertIsNone(snapshot["claudeWeekPct"])
        self.assertEqual(persisted, [])


class ClaudeLimitHeaderTests(unittest.TestCase):
    def setUp(self):
        # The probe lock and the penalty-box file are pointed at a temp
        # directory so the tests never share the real files with a live
        # tokenserver on the same machine -- and never load a real backoff.
        self._lock_dir = tempfile.TemporaryDirectory(prefix="probe-lock-")
        for attr, value in (
                ("_PROBE_LOCK_PATH",
                 Path(self._lock_dir.name) / "claude-probe.lock"),
                ("_PROBE_STATE_PATH",
                 Path(self._lock_dir.name) / "claude-probe-state.json"),
                ("_probe_state_loaded", True),
        ):
            patcher = mock.patch.object(tokenserver, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self._lock_dir.cleanup)

    def test_usage_endpoint_maps_active_fable_scope_without_guessing(self):
        parsed = tokenserver._parse_usage_limits({
            "limits": [
                {"kind": "session", "percent": 2,
                 "resets_at": "2026-08-12T16:00:00+00:00"},
                {"kind": "weekly_all", "percent": 30,
                 "resets_at": "2026-08-14T06:00:00+00:00"},
                {"kind": "weekly_scoped", "percent": 41,
                 "resets_at": "2026-08-14T06:00:00+00:00",
                 "is_active": True,
                 "scope": {"model": {"display_name": "Fable"}}},
            ],
        }, now_ts=1_786_531_200)

        self.assertEqual(parsed["sessionPct"], 2.0)
        self.assertEqual(parsed["weekPct"], 30.0)
        self.assertEqual(parsed["modelPct"], 41.0)
        self.assertEqual(parsed["modelLabel"], "FABLE · WEEK")
        self.assertIn("modelIdentity", parsed)

    def test_usage_endpoint_maps_inactive_fable_pool_with_real_usage(self):
        """The live answer of 2026-08-14: the Fable week at 11 % carried
        is_active=false (the flag marks the BINDING limit, not the pool's
        existence) and the percentage vanished from the glass. Real
        consumption must be shown."""
        parsed = tokenserver._parse_usage_limits({
            "limits": [{
                "kind": "weekly_scoped", "percent": 11,
                "resets_at": "2026-08-21T06:00:00+00:00",
                "is_active": False,
                "scope": {"model": {"id": None, "display_name": "Fable"},
                          "surface": None},
            }],
        }, now_ts=1_786_531_200)

        self.assertEqual(parsed["modelPct"], 11.0)
        self.assertEqual(parsed["modelLabel"], "FABLE · WEEK")

    def test_usage_endpoint_leaves_untouched_inactive_pool_unnamed(self):
        """0 % AND inactive = a never-used model pool -- it takes no space
        on the glass. The line is drawn at real consumption."""
        parsed = tokenserver._parse_usage_limits({
            "limits": [{
                "kind": "weekly_scoped", "percent": 0,
                "resets_at": "2026-08-21T06:00:00+00:00",
                "is_active": False,
                "scope": {"model": {"display_name": "Fable"}},
            }],
        }, now_ts=1_786_531_200)

        self.assertNotIn("modelPct", parsed)
        self.assertNotIn("modelLabel", parsed)

    def test_usage_endpoint_does_not_label_unknown_scoped_pool(self):
        parsed = tokenserver._parse_usage_limits({
            "limits": [{
                "kind": "weekly_scoped", "percent": 41,
                "resets_at": "2026-08-14T06:00:00+00:00",
                "is_active": True,
                "scope": {"model": {"display_name": "Future"}},
            }],
        }, now_ts=1_786_531_200)

        self.assertNotIn("modelPct", parsed)
        self.assertNotIn("modelLabel", parsed)

    def test_ota_available_reads_newest_valid_torget_binary(self):
        """The announcement reads the version from torget.bin's app
        descriptor: right magic, right project, newest mtime wins; junk and
        foreign projects are never announced."""
        def fake_bin(version, project=b"torget"):
            desc = (b"\x32\x54\xcd\xab" + b"\x00" * 12 +
                    version.ljust(32, "\x00").encode() +
                    project.ljust(32, b"\x00"))
            return b"\x00" * 32 + desc

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            old = root / "build" / "torget.bin"
            new = root / "build-diag" / "torget.bin"
            junk = root / "build-x" / "torget.bin"
            for path in (old, new, junk):
                path.parent.mkdir(parents=True)
            old.write_bytes(fake_bin("v0.1.0-old"))
            new.write_bytes(fake_bin("v0.2.0-new"))
            junk.write_bytes(fake_bin("v9.9.9", project=b"vibbe"))
            os.utime(old, (1_000_000, 1_000_000))
            os.utime(new, (2_000_000, 2_000_000))
            os.utime(junk, (3_000_000, 3_000_000))

            with mock.patch.object(tokenserver, "_OTA_BUILD_ROOT", root), \
                    mock.patch.object(tokenserver, "_ota_desc_cache", {}):
                self.assertEqual(
                    tokenserver._ota_available_version(), "v0.2.0-new")

    def test_oauth_candidates_do_not_inspect_processes(self):
        with mock.patch.object(tokenserver, "_IS_WINDOWS", False), \
                mock.patch.object(tokenserver, "_read_keychain_oauth",
                                  return_value=("saved", 1)), \
                mock.patch.object(tokenserver.subprocess, "run") as run:
            self.assertEqual(tokenserver._read_oauth_candidates(), [("saved", 1)])
            run.assert_not_called()

    def test_unrelated_process_token_is_ignored(self):
        unrelated_command = (
            "/usr/bin/python3 worker.py "
            "CLAUDE_CODE_OAUTH_TOKEN=unrelated-secret"
        )
        keychain = json.dumps({
            "claudeAiOauth": {
                "accessToken": "keychain-token",
                "expiresAt": 1_900_000_000_000,
            },
        })

        def run(command, **_kwargs):
            if command[0] == "pgrep":
                return mock.Mock(stdout="456\n")
            if command[0] == "ps":
                return mock.Mock(stdout=unrelated_command)
            if command[0] == "security":
                return mock.Mock(stdout=keychain, returncode=0)
            raise AssertionError(command)

        with mock.patch.object(tokenserver, "_IS_WINDOWS", False), \
                mock.patch.object(tokenserver.subprocess, "run",
                                  side_effect=run):
            candidates = tokenserver._read_oauth_candidates()

        self.assertEqual(
            candidates, [("keychain-token", 1_900_000_000_000)])

    def test_keychain_remains_fallback_without_desktop_process(self):
        keychain = json.dumps({
            "claudeAiOauth": {
                "accessToken": "standalone-token",
                "expiresAt": 1_900_000_000_000,
            },
        })

        def run(command, **_kwargs):
            if command[0] == "pgrep":
                return mock.Mock(stdout="")
            if command[0] == "security":
                return mock.Mock(stdout=keychain, returncode=0)
            raise AssertionError(command)

        with mock.patch.object(tokenserver, "_IS_WINDOWS", False), \
                mock.patch.object(tokenserver.subprocess, "run",
                                  side_effect=run):
            candidates = tokenserver._read_oauth_candidates()

        self.assertEqual(
            candidates, [("standalone-token", 1_900_000_000_000)])

    def test_credential_snapshot_warns_before_expiry_without_exposing_token(self):
        now = 1_800_000_000
        cases = (
            ([], {"status": "unavailable"}),
            ([("process-secret", None)], {"status": "unknown"}),
            ([("ready-secret", (now + 31 * 60) * 1000)],
             {"status": "ready", "expiresInMin": 31}),
            ([("expiring-secret", (now + 20 * 60) * 1000)],
             {"status": "expiring", "expiresInMin": 20}),
            ([("expired-secret", (now - 60) * 1000)],
             {"status": "expired", "expiresInMin": 0}),
        )
        for candidates, expected in cases:
            with self.subTest(expected=expected):
                snapshot = tokenserver._oauth_credential_snapshot(
                    candidates, now_s=now)
                self.assertEqual(snapshot, expected)
                serialized = json.dumps(snapshot)
                for token, _expiry in candidates:
                    self.assertNotIn(token, serialized)

    def test_windows_reads_the_credentials_file_claude_login_writes(self):
        """Windows has no keychain -- `claude login` writes the same
        claudeAiOauth record to %USERPROFILE%\\.claude\\.credentials.json."""
        credentials = json.dumps({
            "claudeAiOauth": {
                "accessToken": "windows-file-token",
                "expiresAt": 1_900_000_000_000,
                "refreshToken": "not-ours-to-touch",
            },
        })

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / ".claude" / ".credentials.json"
            path.parent.mkdir(parents=True)
            path.write_text(credentials, encoding="utf-8")

            with mock.patch.object(tokenserver, "_IS_WINDOWS", True), \
                    mock.patch.object(tokenserver.Path, "home",
                                      return_value=Path(temp_dir)), \
                    mock.patch.object(tokenserver.subprocess, "run",
                                      side_effect=AssertionError(
                                          "no subprocess on Windows")):
                candidates = tokenserver._read_oauth_candidates()

        # The file is the only source: no pgrep, no `security`, no expired
        # process token to sort out.
        self.assertEqual(
            candidates, [("windows-file-token", 1_900_000_000_000)])

    def test_windows_without_a_credentials_file_has_no_candidates(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with mock.patch.object(tokenserver, "_IS_WINDOWS", True), \
                    mock.patch.object(tokenserver.Path, "home",
                                      return_value=Path(temp_dir)):
                self.assertEqual(tokenserver._read_oauth_candidates(), [])

    def test_windows_credentials_file_that_is_garbage_is_not_a_candidate(self):
        """A half-written file during `claude login` must give silence, not a crash."""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / ".claude" / ".credentials.json"
            path.parent.mkdir(parents=True)
            path.write_text('{"claudeAiOauth": {"accessTok',
                            encoding="utf-8")

            with mock.patch.object(tokenserver, "_IS_WINDOWS", True), \
                    mock.patch.object(tokenserver.Path, "home",
                                      return_value=Path(temp_dir)):
                self.assertEqual(tokenserver._read_oauth_candidates(), [])

    def test_macos_ignores_a_credentials_file(self):
        """The Mac reads the keychain. A forgotten .credentials.json on the
        same machine must not sneak in a third candidate."""
        keychain = json.dumps({
            "claudeAiOauth": {
                "accessToken": "keychain-token",
                "expiresAt": 1_900_000_000_000,
            },
        })

        def run(command, **_kwargs):
            if command[0] == "pgrep":
                return mock.Mock(stdout="")
            if command[0] == "security":
                return mock.Mock(stdout=keychain, returncode=0)
            raise AssertionError(command)

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / ".claude" / ".credentials.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({
                "claudeAiOauth": {"accessToken": "stale-file-token"},
            }), encoding="utf-8")

            with mock.patch.object(tokenserver, "_IS_WINDOWS", False), \
                    mock.patch.object(tokenserver.Path, "home",
                                      return_value=Path(temp_dir)), \
                    mock.patch.object(tokenserver.subprocess, "run",
                                      side_effect=run):
                candidates = tokenserver._read_oauth_candidates()

        self.assertEqual(
            candidates, [("keychain-token", 1_900_000_000_000)])

    def test_windows_probe_reaches_the_api_with_the_file_token(self):
        """The whole Windows chain in one sweep: file -> candidate -> lock ->
        API answer. The unit tests above can all pass while the chain is
        still broken."""
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(req.get_header("Authorization"))
            return _FakeUsageResponse({"limits": [
                {"kind": "session", "percent": 12,
                 "resets_at": "2100-01-01T00:00:00+00:00"},
                {"kind": "weekly_all", "percent": 47,
                 "resets_at": "2100-01-02T00:00:00+00:00"},
            ]})

        class FakeMsvcrt:
            LK_NBLCK = 1

            @staticmethod
            def locking(fd, mode, nbytes):
                pass

        with tempfile.TemporaryDirectory() as temp_dir:
            home = Path(temp_dir)
            credentials = home / ".claude" / ".credentials.json"
            credentials.parent.mkdir(parents=True)
            credentials.write_text(json.dumps({
                "claudeAiOauth": {
                    "accessToken": "windows-file-token",
                    "expiresAt": 1_900_000_000_000,
                },
            }), encoding="utf-8")

            with mock.patch.object(tokenserver, "_IS_WINDOWS", True), \
                    mock.patch.object(tokenserver, "fcntl", None), \
                    mock.patch.object(tokenserver, "msvcrt", FakeMsvcrt), \
                    mock.patch.object(tokenserver, "_PROBE_LOCK_PATH",
                                      home / "claude-probe.lock"), \
                    mock.patch.object(tokenserver, "_probe_cooldown_until",
                                      0.0), \
                    mock.patch.object(tokenserver, "_dead_tokens", {}), \
                    mock.patch.object(tokenserver.Path, "home",
                                      return_value=home), \
                    mock.patch.object(tokenserver.subprocess, "run",
                                      side_effect=AssertionError(
                                          "no subprocess on Windows")), \
                    mock.patch.object(tokenserver.urllib.request, "urlopen",
                                      side_effect=fake_urlopen):
                found = tokenserver._probe_limits()

        self.assertEqual(tokenserver._probe_status, "usage_http_200 + ok")
        self.assertEqual(calls, ["Bearer windows-file-token"])
        self.assertEqual(found["sessionPct"], 12.0)
        self.assertEqual(found["weekPct"], 47.0)

    def test_state_dir_is_local_app_data_on_windows(self):
        with mock.patch.object(tokenserver, "_IS_WINDOWS", True), \
                mock.patch.dict(tokenserver.os.environ,
                                {"LOCALAPPDATA": r"C:\Users\erik\AppData\Local"}):
            self.assertEqual(
                tokenserver._state_dir(),
                Path(r"C:\Users\erik\AppData\Local") / "VibePulse")

    def test_state_dir_falls_back_when_localappdata_is_unset(self):
        """A service started without a user environment (Task Scheduler
        under SYSTEM) lacks LOCALAPPDATA -- the path must still be right."""
        env = dict(tokenserver.os.environ)
        env.pop("LOCALAPPDATA", None)
        with mock.patch.object(tokenserver, "_IS_WINDOWS", True), \
                mock.patch.dict(tokenserver.os.environ, env, clear=True), \
                mock.patch.object(tokenserver.Path, "home",
                                  return_value=Path("/home/tester")):
            self.assertEqual(
                tokenserver._state_dir(),
                Path("/home/tester/AppData/Local/VibePulse"))

    def test_state_dir_is_unchanged_on_macos(self):
        with mock.patch.object(tokenserver, "_IS_WINDOWS", False), \
                mock.patch.object(tokenserver.Path, "home",
                                  return_value=Path("/Users/niclas")):
            self.assertEqual(
                tokenserver._state_dir(),
                Path("/Users/niclas/Library/Application Support/VibePulse"))
            self.assertEqual(
                tokenserver._log_dir(), Path("/Users/niclas/Library/Logs"))

    def test_credentials_file_path_sits_under_home(self):
        with mock.patch.object(tokenserver.Path, "home",
                               return_value=Path("/home/tester")):
            self.assertEqual(
                tokenserver._credentials_file_path(),
                Path("/home/tester/.claude/.credentials.json"))

    def test_probe_falls_back_to_keychain_when_process_token_rejected(self):
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append((req.get_full_url(),
                          req.get_header("Authorization")))
            if req.get_header("Authorization") == "Bearer stale-process-token":
                raise urllib.error.HTTPError(
                    req.get_full_url(), 401, "Unauthorized", None, None)
            return _FakeUsageResponse({"limits": [
                {"kind": "session", "percent": 12,
                 "resets_at": "2100-01-01T00:00:00+00:00"},
                {"kind": "weekly_all", "percent": 47,
                 "resets_at": "2100-01-02T00:00:00+00:00"},
            ]})

        with mock.patch.object(
                tokenserver, "_read_oauth_candidates",
                return_value=[("stale-process-token", None),
                              ("fresh-keychain-token", None)]), \
                mock.patch.object(tokenserver, "_dead_tokens", {}), \
                mock.patch.object(tokenserver.urllib.request, "urlopen",
                                  side_effect=fake_urlopen):
            found = tokenserver._probe_limits()

        self.assertEqual(tokenserver._probe_status, "usage_http_200 + ok")
        self.assertEqual(found["sessionPct"], 12.0)
        self.assertEqual([auth for _, auth in calls],
                         ["Bearer stale-process-token",
                          "Bearer fresh-keychain-token"])

    def test_probe_never_resends_a_dead_token(self):
        """The 429 penalty box of 2026-08-14: the keychain token died
        overnight and Desktop's frozen process token was hammered against
        the API every cycle for hours. A value that got a 401 must never
        leave the Mac again."""
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(req.get_header("Authorization"))
            raise urllib.error.HTTPError(
                req.get_full_url(), 401, "Unauthorized", None, None)

        with mock.patch.object(tokenserver, "_read_oauth_candidates",
                               return_value=[("dead-token", None)]), \
                mock.patch.object(tokenserver, "_dead_tokens", {}), \
                mock.patch.object(tokenserver, "_probe_cooldown_until", 0.0), \
                mock.patch.object(tokenserver.urllib.request, "urlopen",
                                  side_effect=fake_urlopen):
            first = tokenserver._probe_limits()
            second = tokenserver._probe_limits()
            status = tokenserver._probe_status

        self.assertIsNone(first)
        self.assertIsNone(second)
        # Exactly ONE network call: the rejection is remembered and the
        # second cycle does not touch the network at all with the dead
        # value.
        self.assertEqual(calls, ["Bearer dead-token"])
        self.assertEqual(status, "token_dead_awaiting_refresh")

    @unittest.skipUnless(fcntl is not None, "POSIX flock regression")
    def test_probe_yields_when_another_instance_holds_the_lock(self):
        """The machine-wide single-probe guarantee: if another process holds
        the lock the cycle does NO network activity at all -- extra
        instances (a worktree, a manual start) become structurally harmless
        for the 429 penalty box."""
        def explode(req, timeout=None):
            raise AssertionError("upstream call although the lock was held")

        holder = open(tokenserver._PROBE_LOCK_PATH, "w")
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with mock.patch.object(tokenserver, "_read_oauth_candidates",
                                   return_value=[("fresh-token", None)]), \
                    mock.patch.object(tokenserver, "_dead_tokens", {}), \
                    mock.patch.object(tokenserver, "_probe_cooldown_until",
                                      0.0), \
                    mock.patch.object(tokenserver, "_probe_headers",
                                      ["anthropic-ratelimit-unified-status"]), \
                    mock.patch.object(tokenserver, "_probe_unknown_buckets",
                                      ["7d_haiku"]), \
                    mock.patch.object(tokenserver.urllib.request, "urlopen",
                                      side_effect=explode):
                found = tokenserver._probe_limits()
                # Codex review of #111: the evidence is the most recent
                # cycle's, and this cycle saw none — an earlier fallback's
                # names must not sit beside the new status.
                self.assertEqual(tokenserver._probe_headers, [])
                self.assertEqual(tokenserver._probe_unknown_buckets, [])
        finally:
            holder.close()

        self.assertIsNone(found)
        self.assertEqual(tokenserver._probe_status,
                         "probe_held_by_other_instance")

    def test_probe_lock_uses_msvcrt_when_there_is_no_fcntl(self):
        """Windows has no fcntl. The single-probe gate must not silently
        vanish there -- it is taken with msvcrt.locking instead, the same
        non-blocking semantics."""
        calls = []

        class FakeMsvcrt:
            LK_NBLCK = 1

            @staticmethod
            def locking(fd, mode, nbytes):
                calls.append((mode, nbytes))

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "claude-probe.lock"
            with mock.patch.object(tokenserver, "_PROBE_LOCK_PATH", path), \
                    mock.patch.object(tokenserver, "fcntl", None), \
                    mock.patch.object(tokenserver, "msvcrt", FakeMsvcrt):
                handle = tokenserver._hold_probe_lock()

            self.assertIsNotNone(handle)
            handle.close()
            self.assertEqual(calls, [(FakeMsvcrt.LK_NBLCK, 1)])
            # The lock must have a byte to sink its teeth into.
            self.assertEqual(path.read_text(encoding="utf-8"), "1")

    def test_probe_lock_yields_when_msvcrt_reports_a_held_range(self):
        class FakeMsvcrt:
            LK_NBLCK = 1

            @staticmethod
            def locking(fd, mode, nbytes):
                raise OSError(13, "Permission denied")

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "claude-probe.lock"
            with mock.patch.object(tokenserver, "_PROBE_LOCK_PATH", path), \
                    mock.patch.object(tokenserver, "fcntl", None), \
                    mock.patch.object(tokenserver, "msvcrt", FakeMsvcrt):
                self.assertIsNone(tokenserver._hold_probe_lock())

    def test_probe_retries_a_refreshed_token_value(self):
        """The dead mark sits on the VALUE: when the source delivers a new
        string (Claude Code renewed it in the keychain) it is tried at
        once."""
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(req.get_header("Authorization"))
            if req.get_header("Authorization") == "Bearer dead-token":
                raise urllib.error.HTTPError(
                    req.get_full_url(), 401, "Unauthorized", None, None)
            return _FakeUsageResponse({"limits": [
                {"kind": "weekly_all", "percent": 41,
                 "resets_at": "2100-01-02T00:00:00+00:00"},
            ]})

        candidates = [[("dead-token", None)], [("refreshed-token", None)]]
        with mock.patch.object(tokenserver, "_read_oauth_candidates",
                               side_effect=lambda: candidates.pop(0)), \
                mock.patch.object(tokenserver, "_dead_tokens", {}), \
                mock.patch.object(tokenserver, "_probe_cooldown_until", 0.0), \
                mock.patch.object(tokenserver.urllib.request, "urlopen",
                                  side_effect=fake_urlopen):
            first = tokenserver._probe_limits()
            second = tokenserver._probe_limits()

        self.assertIsNone(first)
        self.assertEqual(second["weekPct"], 41.0)
        self.assertEqual(calls, ["Bearer dead-token", "Bearer refreshed-token"])

    def test_probe_ok_when_session_window_lapsed(self):
        """Mirrors a live answer of 2026-08-13: the session window had
        lapsed minutes earlier, the week figures were valid. The probe must
        keep them instead of falling through to the header probe."""
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(req.get_full_url())
            return _FakeUsageResponse({"limits": [
                {"kind": "session", "percent": 17,
                 "resets_at": "2020-01-01T00:00:00+00:00", "is_active": False},
                {"kind": "weekly_all", "percent": 60,
                 "resets_at": "2100-08-14T06:00:00+00:00", "is_active": False},
                {"kind": "weekly_scoped", "percent": 79,
                 "resets_at": "2100-08-14T06:00:00+00:00", "is_active": True,
                 "scope": {"model": {"display_name": "Fable"}}},
            ]})

        with mock.patch.object(tokenserver, "_read_oauth_candidates",
                               return_value=[("fresh-token", None)]), \
                mock.patch.object(tokenserver.urllib.request, "urlopen",
                                  side_effect=fake_urlopen):
            found = tokenserver._probe_limits()

        self.assertEqual(tokenserver._probe_status, "usage_http_200 + ok")
        self.assertNotIn("sessionPct", found)
        self.assertEqual(found["weekPct"], 60.0)
        self.assertEqual(found["modelPct"], 79.0)
        self.assertEqual(found["modelLabel"], "FABLE · WEEK")
        self.assertEqual(calls, ["https://api.anthropic.com/api/oauth/usage"])

    def test_probe_backs_off_on_rate_limit(self):
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(req.get_full_url())
            raise urllib.error.HTTPError(
                req.get_full_url(), 429, "Too Many Requests", None, None)

        with mock.patch.object(tokenserver, "_probe_cooldown_until", 0.0), \
                mock.patch.object(tokenserver, "_read_oauth_candidates",
                                  return_value=[("a", None), ("b", None)]), \
                mock.patch.object(tokenserver.urllib.request, "urlopen",
                                  side_effect=fake_urlopen):
            first = tokenserver._probe_limits()
            second = tokenserver._probe_limits()
            status = tokenserver._probe_status

        self.assertIsNone(first)
        self.assertIsNone(second)
        self.assertTrue(status.startswith("usage_http_429 + backoff_until_"),
                        status)
        # A 429 aborts the cycle at once: no second source, no header
        # probe, and the next cycle does not touch the network at all
        # during the cooldown.
        self.assertEqual(len(calls), 1)

    def test_probe_backoff_interval_grows_with_failures(self):
        with mock.patch.object(tokenserver, "_probe_status",
                               "usage_request_failed: TimeoutError"):
            with mock.patch.object(tokenserver, "_probe_failure_streak", 0):
                self.assertEqual(tokenserver._probe_interval_s(), 240)
            with mock.patch.object(tokenserver, "_probe_failure_streak", 1):
                self.assertEqual(tokenserver._probe_interval_s(), 480)
            with mock.patch.object(tokenserver, "_probe_failure_streak", 5):
                self.assertEqual(tokenserver._probe_interval_s(), 960)

    def test_local_auth_wait_states_retry_quickly(self):
        for status in ("no_claude_oauth_token",
                       "token_expired_18:15",
                       "token_dead_awaiting_refresh"):
            with self.subTest(status=status), \
                    mock.patch.object(tokenserver, "_probe_status", status), \
                    mock.patch.object(tokenserver, "_probe_failure_streak", 5):
                self.assertEqual(tokenserver._probe_interval_s(), 15.0)

    def test_expired_token_recheck_makes_no_upstream_request(self):
        expired_ms = (time.time() - 60) * 1000
        with mock.patch.object(tokenserver, "_read_oauth_candidates",
                               return_value=[("expired", expired_ms)]), \
                mock.patch.object(tokenserver, "_dead_tokens", {}), \
                mock.patch.object(tokenserver.urllib.request, "urlopen",
                                  side_effect=AssertionError(
                                      "expired token reached the network")):
            found = tokenserver._probe_limits_locked()

        self.assertIsNone(found)
        self.assertTrue(tokenserver._probe_status.startswith("token_expired_"))

    def test_renewed_token_is_used_on_next_local_recheck(self):
        expired_ms = (time.time() - 60) * 1000
        candidates = [[("old", expired_ms)], [("renewed", None)]]
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append(request.get_header("Authorization"))
            return _FakeUsageResponse({"limits": [{
                "kind": "weekly_all",
                "percent": 7,
                "resets_at": "2100-01-02T00:00:00+00:00",
            }]})

        with mock.patch.object(tokenserver, "_read_oauth_candidates",
                               side_effect=candidates), \
                mock.patch.object(tokenserver, "_dead_tokens", {}), \
                mock.patch.object(tokenserver.urllib.request, "urlopen",
                                  side_effect=fake_urlopen):
            first = tokenserver._probe_limits_locked()
            second = tokenserver._probe_limits_locked()

        self.assertIsNone(first)
        self.assertEqual(second["weekPct"], 7.0)
        self.assertEqual(calls, ["Bearer renewed"])

    def test_probe_respects_persisted_cooldown_across_restart(self):
        """The penalty box must not be forgotten by a restart: a future
        cooldown on disk must stop the cycle before ANY network activity."""
        def explode(req, timeout=None):
            raise AssertionError("upstream call despite a persisted backoff")

        tokenserver._PROBE_STATE_PATH.write_text(
            json.dumps({"cooldown_until": time.time() + 3600}),
            encoding="utf-8")
        with mock.patch.object(tokenserver, "_claude_oauth_probe_enabled", True), \
                mock.patch.object(tokenserver, "_probe_state_loaded", False), \
                mock.patch.object(tokenserver, "_probe_cooldown_until", 0.0), \
                mock.patch.object(tokenserver, "_read_oauth_candidates",
                                  return_value=[("fresh-token", None)]), \
                mock.patch.object(tokenserver.urllib.request, "urlopen",
                                  side_effect=explode):
            found = tokenserver._probe_limits()
            status = tokenserver._probe_status

        self.assertIsNone(found)
        self.assertIn("persisted", status)

    def test_a_persisted_cooldown_is_published_with_its_schedule(self):
        # Codex review of #111: the persisted path published status and
        # cooldown, then _refresh_limits recorded the streak and timestamp
        # in a later critical section, so GET / could pair the persisted
        # status with streak 0 and a null age.
        tokenserver._PROBE_STATE_PATH.write_text(
            json.dumps({"cooldown_until": time.time() + 3600}),
            encoding="utf-8")
        seen = []
        real_note = tokenserver._note_probe_schedule_locked

        def spy_note(refreshed):
            # Called while the lock is held: the status must already be
            # the persisted one in this very section.
            seen.append(tokenserver._probe_status)
            real_note(refreshed)

        with mock.patch.object(tokenserver, "_claude_oauth_probe_enabled", True), \
                mock.patch.object(tokenserver, "_probe_state_loaded", False), \
                mock.patch.object(tokenserver, "_probe_cooldown_until", 0.0), \
                mock.patch.object(tokenserver, "_probe_status", "not_run"), \
                mock.patch.object(tokenserver, "_probe_failure_streak", 0), \
                mock.patch.object(tokenserver, "_last_probed", 0.0), \
                mock.patch.object(tokenserver, "_probe_cycle_published",
                                  False), \
                mock.patch.object(tokenserver, "_note_probe_schedule_locked",
                                  side_effect=spy_note), \
                mock.patch.object(tokenserver.urllib.request, "urlopen",
                                  side_effect=AssertionError("no upstream")):
            self.assertIsNone(tokenserver._probe_limits())
            view = tokenserver._probe_view()
            self.assertEqual(len(seen), 1)
            self.assertIn("(persisted)", seen[0])
            self.assertIn("(persisted)", view["claudeProbe"])
            self.assertEqual(view["claudeProbeStreak"], 1)
            self.assertIsNotNone(view["claudeProbeAgeS"])
            self.assertGreater(view["claudeProbeCooldownLeftS"], 3000)
            self.assertTrue(tokenserver._probe_cycle_published)

    def test_probe_ignores_expired_persisted_cooldown(self):
        tokenserver._PROBE_STATE_PATH.write_text(
            json.dumps({"cooldown_until": time.time() - 60}),
            encoding="utf-8")

        def fake_urlopen(req, timeout=None):
            return _FakeUsageResponse({"limits": [
                {"kind": "weekly_all", "percent": 12,
                 "resets_at": "2100-01-02T00:00:00+00:00"},
            ]})

        with mock.patch.object(tokenserver, "_probe_state_loaded", False), \
                mock.patch.object(tokenserver, "_probe_cooldown_until", 0.0), \
                mock.patch.object(tokenserver, "_dead_tokens", {}), \
                mock.patch.object(tokenserver, "_read_oauth_candidates",
                                  return_value=[("fresh-token", None)]), \
                mock.patch.object(tokenserver.urllib.request, "urlopen",
                                  side_effect=fake_urlopen):
            found = tokenserver._probe_limits()

        self.assertEqual(found["weekPct"], 12.0)

    def test_rate_limit_persists_cooldown_to_disk(self):
        def fake_urlopen(req, timeout=None):
            raise urllib.error.HTTPError(
                req.get_full_url(), 429, "Too Many Requests", None, None)

        with mock.patch.object(tokenserver, "_probe_cooldown_until", 0.0), \
                mock.patch.object(tokenserver, "_dead_tokens", {}), \
                mock.patch.object(tokenserver, "_read_oauth_candidates",
                                  return_value=[("fresh-token", None)]), \
                mock.patch.object(tokenserver.urllib.request, "urlopen",
                                  side_effect=fake_urlopen):
            tokenserver._probe_limits()

        saved = json.loads(
            tokenserver._PROBE_STATE_PATH.read_text(encoding="utf-8"))
        self.assertGreater(saved["cooldown_until"], time.time() + 500)

    def test_refresh_updates_failure_streak(self):
        with mock.patch.object(tokenserver, "_probe_failure_streak", 0), \
                mock.patch.object(tokenserver, "_last_limits", None), \
                mock.patch.object(tokenserver, "_last_probed", 0.0), \
                mock.patch.object(tokenserver, "_limits_refreshing", False), \
                mock.patch.object(tokenserver, "_probe_limits",
                                  return_value=None):
            tokenserver._refresh_limits()
            self.assertEqual(tokenserver._probe_failure_streak, 1)
            tokenserver._refresh_limits()
            self.assertEqual(tokenserver._probe_failure_streak, 2)
        with mock.patch.object(tokenserver, "_probe_failure_streak", 4), \
                mock.patch.object(tokenserver, "_last_limits", None), \
                mock.patch.object(tokenserver, "_last_probed", 0.0), \
                mock.patch.object(tokenserver, "_limits_refreshing", False), \
                mock.patch.object(tokenserver, "_probe_limits",
                                  return_value={"weekPct": 60.0}):
            tokenserver._refresh_limits()
            self.assertEqual(tokenserver._probe_failure_streak, 0)

    def test_probe_gives_up_when_every_candidate_is_rejected(self):
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(req.get_full_url())
            raise urllib.error.HTTPError(
                req.get_full_url(), 401, "Unauthorized", None, None)

        with mock.patch.object(
                tokenserver, "_read_oauth_candidates",
                return_value=[("stale-a", None), ("stale-b", None)]), \
                mock.patch.object(tokenserver.urllib.request, "urlopen",
                                  side_effect=fake_urlopen):
            found = tokenserver._probe_limits()

        self.assertIsNone(found)
        self.assertEqual(tokenserver._probe_status, "usage_http_401")
        # Both sources were tried against the usage contract, and the dead
        # token was never passed on to the header probe.
        self.assertEqual(calls, [
            "https://api.anthropic.com/api/oauth/usage",
            "https://api.anthropic.com/api/oauth/usage",
        ])

    def _headers(self, model_bucket):
        return {
            "anthropic-ratelimit-unified-5h-utilization": "0.12",
            "anthropic-ratelimit-unified-5h-reset": "3600",
            "anthropic-ratelimit-unified-7d-utilization": "0.47",
            "anthropic-ratelimit-unified-7d-reset": "7200",
            f"anthropic-ratelimit-unified-{model_bucket}-utilization": "0.73",
            f"anthropic-ratelimit-unified-{model_bucket}-reset": "10800",
        }

    def test_named_model_week_buckets_keep_their_real_english_label(self):
        cases = {
            "7d_fable": "FABLE · WEEK",
            "7d_opus": "OPUS · WEEK",
            "7d_sonnet": "SONNET · WEEK",
        }

        for bucket, expected in cases.items():
            with self.subTest(bucket=bucket):
                parsed = tokenserver._parse_limit_headers(
                    self._headers(bucket), now_ts=1_800_000_000)
                self.assertEqual(parsed["modelLabel"], expected)
                self.assertEqual(parsed["modelPct"], 73.0)

    def test_generic_model_week_has_no_invented_model_label(self):
        parsed = tokenserver._parse_limit_headers(
            self._headers("7d_model"), now_ts=1_800_000_000)

        self.assertEqual(parsed["modelPct"], 73.0)
        self.assertNotIn("modelLabel", parsed)

    def test_generic_week_does_not_become_a_model_week(self):
        headers = {
            "anthropic-ratelimit-unified-5h-utilization": "12",
            "anthropic-ratelimit-unified-7d-utilization": "47",
        }

        parsed = tokenserver._parse_limit_headers(
            headers, now_ts=1_800_000_000)

        self.assertEqual(parsed["weekPct"], 47.0)
        self.assertNotIn("modelPct", parsed)
        self.assertNotIn("modelLabel", parsed)

    def test_unknown_named_week_cannot_overwrite_general_week(self):
        headers = self._headers("7d_haiku")

        parsed = tokenserver._parse_limit_headers(
            headers, now_ts=1_800_000_000)

        self.assertEqual(parsed["weekPct"], 47.0)
        self.assertNotIn("modelPct", parsed)
        self.assertEqual(parsed["unknownBuckets"], ["7d_haiku"])

    def test_snapshot_never_infers_label_from_active_agent_model(self):
        base = {
            "v": 1,
            "dayTokens": 0,
            "dayTokensPerHour": 0,
            "daySessions": 0,
            "monthTokens": 0,
            "at": "2026-08-07T10:00:00+02:00",
        }
        with tempfile.TemporaryDirectory() as temp_dir, \
                mock.patch.object(tokenserver, "_compute", return_value=base), \
                mock.patch.object(tokenserver, "get_limits", return_value={
                    "sessionPct": 12.0,
                    "modelPct": 73.0,
                    "modelResetAt": 1_800_001_800,
                    "modelObservedAt": 1_800_000_000,
                    "modelIdentity": tokenserver._quota_identity(
                        "claude", "model_weekly"),
                }), \
                mock.patch.object(tokenserver, "_read_codex_limits",
                                  return_value={}), \
                mock.patch.object(
                    tokenserver, "_persist_quota_records_async"):
            # Seed a completed first scan: since issue #62 a None result
            # is answered with a placeholder while the scan runs in the
            # background, and these tests are about the quota fields.
            tokenserver._last_result = tokenserver._compute(Path("/unused"))
            tokenserver._last_computed = time.monotonic()
            snapshot = tokenserver.get_snapshot(
                Path("/unused"), history=StubHistory(),
                now_ts=1_800_000_000,
                quota_cache=QuotaCache(Path(temp_dir) / "quota.json"))

        self.assertEqual(snapshot["claudeModelWeekPct"], 73.0)
        self.assertIsNone(snapshot["claudeModelWeekLabel"])

    def test_stale_limits_refresh_in_background_without_blocking_response(self):
        started = threading.Event()
        release = threading.Event()

        def slow_probe():
            started.set()
            release.wait(timeout=1)
            return {"weekPct": 48.0}

        previous = (
            tokenserver._last_limits,
            tokenserver._last_probed,
            tokenserver._limits_refreshing,
        )
        try:
            tokenserver._last_limits = {"weekPct": 47.0}
            tokenserver._last_probed = 0.0
            tokenserver._limits_refreshing = False
            with mock.patch.object(tokenserver, "_claude_oauth_probe_enabled", True), \
                    mock.patch.object(
                    tokenserver, "_probe_limits", side_effect=slow_probe):
                before = time.perf_counter()
                limits = tokenserver.get_limits()
                elapsed = time.perf_counter() - before
                self.assertTrue(started.wait(timeout=0.2))
                self.assertLess(elapsed, 0.1)
                self.assertEqual(limits, {"weekPct": 47.0})
                release.set()
                for _ in range(20):
                    if not tokenserver._limits_refreshing:
                        break
                    time.sleep(0.01)
                self.assertEqual(tokenserver._last_limits,
                                 {"weekPct": 48.0})
        finally:
            release.set()
            (tokenserver._last_limits,
             tokenserver._last_probed,
             tokenserver._limits_refreshing) = previous

    def test_failed_background_refresh_marks_latest_attempt_failed(self):
        previous = (
            tokenserver._last_limits,
            tokenserver._last_probed,
            tokenserver._limits_refreshing,
        )
        try:
            tokenserver._last_limits = {"weekPct": 47.0}
            tokenserver._last_probed = 0.0
            tokenserver._limits_refreshing = False
            with mock.patch.object(tokenserver, "_claude_oauth_probe_enabled", True), \
                    mock.patch.object(
                    tokenserver, "_probe_limits", return_value=None):
                self.assertEqual(tokenserver.get_limits(),
                                 {"weekPct": 47.0})
                for _ in range(20):
                    if not tokenserver._limits_refreshing:
                        break
                    time.sleep(0.01)
            self.assertIsNone(tokenserver._last_limits)
        finally:
            (tokenserver._last_limits,
             tokenserver._last_probed,
             tokenserver._limits_refreshing) = previous

    # --- OBS-20: the keychain says why, not just (None, None) ---

    def test_keychain_reason_names_each_failure_cause(self):
        cases = [
            ("security_missing", FileNotFoundError("security"),
             "keychain_security_missing"),
            ("timeout", tokenserver.subprocess.TimeoutExpired("security", 10),
             "keychain_timeout"),
            ("no_entry", mock.Mock(stdout="", returncode=44),
             "keychain_no_entry"),
            ("denied", mock.Mock(stdout="", returncode=51),
             "keychain_denied_or_locked (exit 51)"),
            ("malformed", mock.Mock(stdout="not json\n", returncode=0),
             "keychain_malformed"),
            ("list_body", mock.Mock(stdout="[1, 2]\n", returncode=0),
             "keychain_malformed"),
            ("no_token", mock.Mock(stdout='{"claudeAiOauth": {}}\n',
                                   returncode=0),
             "keychain_entry_without_token"),
        ]
        for name, outcome, expected in cases:
            with self.subTest(name=name), \
                    mock.patch.object(tokenserver, "_keychain_reason", None), \
                    mock.patch.object(tokenserver, "_keychain_reason_logged",
                                      None), \
                    mock.patch.object(
                        tokenserver.subprocess, "run",
                        side_effect=(outcome if isinstance(outcome, Exception)
                                     else None),
                        return_value=(None if isinstance(outcome, Exception)
                                      else outcome)):
                self.assertEqual(tokenserver._read_keychain_oauth(),
                                 (None, None))
                self.assertEqual(tokenserver._keychain_reason, expected)

    def test_keychain_success_clears_the_reason_and_returns_the_record(self):
        record = json.dumps({"claudeAiOauth": {
            "accessToken": "kc-token", "expiresAt": 1900000000000}})
        with mock.patch.object(tokenserver, "_keychain_reason",
                               "keychain_no_entry"), \
                mock.patch.object(tokenserver, "_keychain_reason_logged",
                                  "keychain_no_entry"), \
                mock.patch.object(tokenserver.subprocess, "run",
                                  return_value=mock.Mock(stdout=record,
                                                         returncode=0)):
            self.assertEqual(tokenserver._read_keychain_oauth(),
                             ("kc-token", 1900000000000))
            self.assertIsNone(tokenserver._keychain_reason)

    def test_keychain_reason_logs_transitions_only(self):
        denied = mock.Mock(stdout="", returncode=51)
        record = json.dumps({"claudeAiOauth": {
            "accessToken": "kc-token", "expiresAt": 1900000000000}})
        with mock.patch.object(tokenserver, "_keychain_reason", None), \
                mock.patch.object(tokenserver, "_keychain_reason_logged",
                                  tokenserver._KEYCHAIN_UNLOGGED), \
                mock.patch.object(tokenserver.subprocess, "run",
                                  side_effect=[denied, denied, mock.Mock(
                                      stdout=record, returncode=0),
                                      mock.Mock(stdout=record, returncode=0),
                                      denied]), \
                self.assertLogs("tokenserver", level="INFO") as captured:
            for _ in range(5):
                tokenserver._read_keychain_oauth()
        lines = [line for line in captured.output if "claude-keychain" in line]
        self.assertEqual(len(lines), 3)
        self.assertIn("start -> keychain_denied_or_locked (exit 51)", lines[0])
        self.assertIn("keychain_denied_or_locked (exit 51) -> ok", lines[1])
        # Codex review of #111: a failure after a recovery is a regression
        # from ok, not a second start -- None means "read fine", and only
        # the sentinel means "nothing logged yet".
        self.assertIn("ok -> keychain_denied_or_locked (exit 51)", lines[2])
        self.assertNotIn("kc-token", "\n".join(captured.output))

    def test_first_keychain_success_logs_start_to_ok_once(self):
        record = json.dumps({"claudeAiOauth": {
            "accessToken": "kc-token", "expiresAt": 1900000000000}})
        with mock.patch.object(tokenserver, "_keychain_reason", None), \
                mock.patch.object(tokenserver, "_keychain_reason_logged",
                                  tokenserver._KEYCHAIN_UNLOGGED), \
                mock.patch.object(tokenserver.subprocess, "run",
                                  return_value=mock.Mock(stdout=record,
                                                         returncode=0)), \
                self.assertLogs("tokenserver", level="INFO") as captured:
            tokenserver._read_keychain_oauth()
            tokenserver._read_keychain_oauth()
        lines = [line for line in captured.output if "claude-keychain" in line]
        self.assertEqual(len(lines), 1)
        self.assertIn("start -> ok", lines[0])

    def test_probe_status_carries_the_keychain_reason_on_macos(self):
        with mock.patch.object(tokenserver, "_IS_WINDOWS", False), \
                mock.patch.object(tokenserver, "_read_oauth_candidates",
                                  return_value=[]), \
                mock.patch.object(tokenserver, "_keychain_reason",
                                  "keychain_denied_or_locked (exit 51)"):
            self.assertIsNone(tokenserver._probe_limits_locked())
            self.assertEqual(
                tokenserver._probe_status,
                "no_claude_oauth_token: keychain_denied_or_locked (exit 51)")
            self.assertEqual(tokenserver._claude_credential, {
                "status": "unavailable",
                "reason": "keychain_denied_or_locked (exit 51)"})
        # The auth-recovery cadence keys on the prefix, so it still applies.
        with mock.patch.object(
                tokenserver, "_probe_status",
                "no_claude_oauth_token: keychain_denied_or_locked (exit 51)"):
            self.assertEqual(tokenserver._probe_interval_s(),
                             tokenserver.AUTH_RECOVERY_EVERY_S)

    def test_windows_has_no_keychain_reason_to_report(self):
        with mock.patch.object(tokenserver, "_IS_WINDOWS", True), \
                mock.patch.object(tokenserver, "_read_oauth_candidates",
                                  return_value=[]), \
                mock.patch.object(tokenserver, "_keychain_reason",
                                  "keychain_no_entry"):
            self.assertIsNone(tokenserver._probe_limits_locked())
            self.assertEqual(tokenserver._probe_status,
                             "no_claude_oauth_token")
            self.assertEqual(tokenserver._claude_credential,
                             {"status": "unavailable"})

    # --- OBS-18: one published outcome per cycle, no stale evidence ---

    def test_a_cycle_that_skips_the_fallback_clears_old_header_names(self):
        def fake_urlopen(req, timeout=None):
            raise urllib.error.HTTPError(
                req.get_full_url(), 401, "Unauthorized", None, None)

        with mock.patch.object(tokenserver, "_probe_headers", [
                    "anthropic-ratelimit-unified-7d-utilization"]), \
                mock.patch.object(tokenserver, "_probe_unknown_buckets",
                                  ["7d_haiku"]), \
                mock.patch.object(tokenserver, "_dead_tokens", {}), \
                mock.patch.object(tokenserver, "_read_oauth_candidates",
                                  return_value=[("stale", None)]), \
                mock.patch.object(tokenserver.urllib.request, "urlopen",
                                  side_effect=fake_urlopen):
            self.assertIsNone(tokenserver._probe_limits_locked())
            self.assertEqual(tokenserver._probe_status, "usage_http_401")
            self.assertEqual(tokenserver._probe_headers, [])
            self.assertEqual(tokenserver._probe_unknown_buckets, [])

    def test_status_is_published_once_at_the_end_of_the_cycle(self):
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append(tokenserver._probe_status)
            if "usage" in req.get_full_url():
                raise urllib.error.URLError("dns")
            raise urllib.error.HTTPError(
                req.get_full_url(), 500, "Server Error", None, None)

        with mock.patch.object(tokenserver, "_probe_status",
                               "usage_http_200 + ok"), \
                mock.patch.object(tokenserver, "_dead_tokens", {}), \
                mock.patch.object(tokenserver, "_read_oauth_candidates",
                                  return_value=[("fresh-token", None)]), \
                mock.patch.object(tokenserver.urllib.request, "urlopen",
                                  side_effect=fake_urlopen):
            self.assertIsNone(tokenserver._probe_limits_locked())
            final = tokenserver._probe_status

        # Only the read-only usage request runs; no message fallback.
        self.assertEqual(seen, ["usage_http_200 + ok"])
        self.assertEqual(final, "usage_request_failed: URLError")

    def test_a_crashing_cycle_publishes_the_crash_with_empty_evidence(self):
        with mock.patch.object(tokenserver, "_probe_status",
                               "usage_http_200 + ok"), \
                mock.patch.object(tokenserver, "_probe_headers", ["h"]), \
                mock.patch.object(tokenserver, "_probe_unknown_buckets",
                                  ["7d_haiku"]), \
                mock.patch.object(tokenserver, "_probe_status_logged",
                                  "usage_http_200 + ok"), \
                mock.patch.object(tokenserver, "_probe_failure_streak", 0), \
                mock.patch.object(tokenserver, "_last_limits", {"weekPct": 1}), \
                mock.patch.object(tokenserver, "_last_probed", 0.0), \
                mock.patch.object(tokenserver, "_limits_refreshing", True), \
                mock.patch.object(tokenserver, "_read_oauth_candidates",
                                  side_effect=KeyError("boom")), \
                self.assertLogs("tokenserver", level="INFO"):
            tokenserver._refresh_limits()
            self.assertEqual(tokenserver._probe_status,
                             "probe_crashed: KeyError")
            # A status-only cycle publishes empty evidence, not the
            # previous cycle's (Codex review of #111).
            self.assertEqual(tokenserver._probe_headers, [])
            self.assertEqual(tokenserver._probe_unknown_buckets, [])

    def test_a_cycle_publishes_its_backoff_with_its_outcome(self):
        # Codex review of #111: the streak and timestamp used to be written
        # later, in _refresh_limits, so GET / could pair a new status with
        # the previous cycle's backoff.
        def fake_urlopen(req, timeout=None):
            raise urllib.error.HTTPError(
                req.get_full_url(), 401, "Unauthorized", None, None)

        with mock.patch.object(tokenserver, "_probe_failure_streak", 2), \
                mock.patch.object(tokenserver, "_last_probed", 0.0), \
                mock.patch.object(tokenserver, "_probe_cycle_published",
                                  False), \
                mock.patch.object(tokenserver, "_dead_tokens", {}), \
                mock.patch.object(tokenserver, "_read_oauth_candidates",
                                  return_value=[("stale", None)]), \
                mock.patch.object(tokenserver.urllib.request, "urlopen",
                                  side_effect=fake_urlopen):
            self.assertIsNone(tokenserver._probe_limits_locked())
            # Streak and timestamp landed with the status, in one section.
            self.assertEqual(tokenserver._probe_failure_streak, 3)
            self.assertGreater(tokenserver._last_probed, 0.0)
            self.assertTrue(tokenserver._probe_cycle_published)

        # And _refresh_limits does not count the same cycle twice.
        with mock.patch.object(tokenserver, "_probe_failure_streak", 0), \
                mock.patch.object(tokenserver, "_last_limits", None), \
                mock.patch.object(tokenserver, "_last_probed", 0.0), \
                mock.patch.object(tokenserver, "_limits_refreshing", True), \
                mock.patch.object(tokenserver, "_probe_cycle_published",
                                  False), \
                mock.patch.object(tokenserver, "_probe_status_logged",
                                  "usage_http_401"), \
                mock.patch.object(tokenserver, "_dead_tokens", {}), \
                mock.patch.object(tokenserver, "_probe_cooldown_until", 0.0), \
                mock.patch.object(tokenserver, "_read_oauth_candidates",
                                  return_value=[("stale", None)]), \
                mock.patch.object(tokenserver.urllib.request, "urlopen",
                                  side_effect=fake_urlopen):
            tokenserver._refresh_limits()
            self.assertEqual(tokenserver._probe_failure_streak, 1)
            self.assertFalse(tokenserver._probe_cycle_published)
            self.assertFalse(tokenserver._limits_refreshing)

    def test_a_429_publishes_its_cooldown_with_its_status(self):
        # Codex review of #111: the cooldown used to be assigned on the
        # probe thread outside _limits_lock, so GET / could pair the new
        # rest with the previous cycle's status and streak.
        def fake_urlopen(req, timeout=None):
            raise urllib.error.HTTPError(
                req.get_full_url(), 429, "Too Many Requests", None, None)

        published = []

        def spy_publish(outcome, refreshed):
            # What the world can see the moment the outcome lands.
            self.assertIsNotNone(outcome.cooldown_until)
            self.assertTrue(outcome.status.startswith(
                "usage_http_429 + backoff_until_"), outcome.status)
            published.append(tokenserver._probe_cooldown_until)
            real_publish(outcome, refreshed)

        real_publish = tokenserver._publish_probe_outcome
        with mock.patch.object(tokenserver, "_claude_oauth_probe_enabled", True), \
                mock.patch.object(tokenserver, "_probe_cooldown_until", 0.0), \
                mock.patch.object(tokenserver, "_probe_status", "not_run"), \
                mock.patch.object(tokenserver, "_probe_failure_streak", 0), \
                mock.patch.object(tokenserver, "_last_probed", 0.0), \
                mock.patch.object(tokenserver, "_dead_tokens", {}), \
                mock.patch.object(tokenserver, "_save_probe_state") as saved, \
                mock.patch.object(tokenserver, "_publish_probe_outcome",
                                  side_effect=spy_publish), \
                mock.patch.object(tokenserver, "_read_oauth_candidates",
                                  return_value=[("fresh-token", None)]), \
                mock.patch.object(tokenserver.urllib.request, "urlopen",
                                  side_effect=fake_urlopen):
            self.assertIsNone(tokenserver._probe_limits_locked())
            view = tokenserver._probe_view()
            # Before publish the global was untouched; after it the view
            # pairs the 429 status, its streak and its rest.
            self.assertEqual(published, [0.0])
            self.assertGreater(tokenserver._probe_cooldown_until,
                               time.time() + 500)
            self.assertTrue(view["claudeProbe"].startswith(
                "usage_http_429 + backoff_until_"))
            self.assertEqual(view["claudeProbeStreak"], 1)
            self.assertGreater(view["claudeProbeCooldownLeftS"], 500)
            # The persisted value is the published one.
            saved.assert_called_once_with(tokenserver._probe_cooldown_until)

    def test_probe_view_reports_disabled_and_enabled_states(self):
        with mock.patch.object(tokenserver, "_probe_status", "not_run"), \
                mock.patch.object(tokenserver, "_claude_credential",
                                  {"status": "ready", "expiresInMin": 9}):
            with mock.patch.object(tokenserver, "_claude_oauth_probe_enabled", False):
                view = tokenserver._probe_view()
                self.assertEqual(view["claudeProbe"], "disabled")
                self.assertEqual(view["claudeCredential"], {"status": "not_required"})
            with mock.patch.object(tokenserver, "_claude_oauth_probe_enabled", True):
                view = tokenserver._probe_view()
                self.assertEqual(view["claudeProbe"], "not_run")
                self.assertEqual(view["claudeCredential"]["status"], "ready")

    def test_probe_view_copies_every_correlated_field_under_one_lock(self):
        with mock.patch.object(tokenserver, "_claude_oauth_probe_enabled", True), \
                mock.patch.object(tokenserver, "_probe_status",
                               "usage_http_401"), \
                mock.patch.object(tokenserver, "_probe_failure_streak", 1), \
                mock.patch.object(tokenserver, "_last_probed", 0.0), \
                mock.patch.object(tokenserver, "_probe_cooldown_until", 0.0), \
                mock.patch.object(tokenserver, "_claude_credential",
                                  {"status": "ready", "expiresInMin": 9}), \
                mock.patch.object(tokenserver, "_probe_headers", ["h"]), \
                mock.patch.object(tokenserver, "_probe_unknown_buckets",
                                  ["7d_haiku"]):
            view = tokenserver._probe_view()
            self.assertEqual(view["claudeProbe"], "usage_http_401")
            self.assertEqual(view["claudeCredential"],
                             {"status": "ready", "expiresInMin": 9})
            self.assertEqual(view["ratelimitHeaders"], ["h"])
            self.assertEqual(view["unknownRateLimitBuckets"], ["7d_haiku"])
            self.assertEqual(view["claudeProbeStreak"], 1)
            # Copies, not the live lists: a later cycle cannot mutate a
            # served payload under a slow writer.
            view["ratelimitHeaders"].append("x")
            self.assertEqual(tokenserver._probe_headers, ["h"])

    def test_probe_diagnostics_expose_the_backoff_state(self):
        with mock.patch.object(tokenserver, "_probe_status",
                               "usage_http_401"), \
                mock.patch.object(tokenserver, "_probe_failure_streak", 2), \
                mock.patch.object(tokenserver, "_last_probed",
                                  time.monotonic() - 30), \
                mock.patch.object(tokenserver, "_probe_cooldown_until",
                                  time.time() + 300):
            diagnostics = tokenserver._probe_diagnostics()
        self.assertEqual(diagnostics["claudeProbeStreak"], 2)
        self.assertEqual(diagnostics["claudeProbeIntervalS"],
                         tokenserver.LIMITS_EVERY_S * 4)
        self.assertTrue(295 <= diagnostics["claudeProbeCooldownLeftS"] <= 300)
        self.assertTrue(29 <= diagnostics["claudeProbeAgeS"] <= 31)

        with mock.patch.object(tokenserver, "_probe_status", "not_run"), \
                mock.patch.object(tokenserver, "_probe_failure_streak", 0), \
                mock.patch.object(tokenserver, "_last_probed", 0.0), \
                mock.patch.object(tokenserver, "_probe_cooldown_until", 0.0):
            diagnostics = tokenserver._probe_diagnostics()
        self.assertEqual(diagnostics, {
            "claudeProbeStreak": 0,
            "claudeProbeIntervalS": tokenserver.LIMITS_EVERY_S,
            "claudeProbeCooldownLeftS": None,
            "claudeProbeAgeS": None,
        })


class CodexLimitLogTests(unittest.TestCase):
    @staticmethod
    def _event(rate_limits, timestamp="2026-08-07T10:00:00Z"):
        return {
            "timestamp": timestamp,
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": None,
                "rate_limits": rate_limits,
            },
        }

    @staticmethod
    def _limits(pct, reset_at=1_900_000_000, *, name=None,
                window_minutes=10080, limit_id="synthetic-general"):
        result = {
            "limit_id": limit_id,
            "primary": {
                "used_percent": pct,
                "window_minutes": window_minutes,
                "resets_at": reset_at,
            },
        }
        if name is not None:
            result["limit_name"] = name
        return result

    def test_codex_window_value_preserves_used_percent(self):
        window = {
            "used_percent": 57.0,
            "window_minutes": 10080,
            "resets_at": 1_900_000_000,
        }
        pct, reset_min, window_min = tokenserver._codex_window(
            window, now_ts=1_899_996_400)
        self.assertEqual(pct, 57.0)
        self.assertEqual(reset_min, 60)
        self.assertEqual(window_min, 10080)

    def test_app_server_uses_shared_codex_resolver(self):
        expected = (
            r"C:\Users\Tester\AppData\Local\Programs\OpenAI\Codex\bin\codex.exe")
        with mock.patch.object(
                tokenserver, "resolve_codex_executable",
                return_value=expected):
            self.assertEqual(tokenserver._codex_app_server_command(), expected)

    def _fake_app_server(self, temp_dir, body):
        """An executable that speaks the app-server protocol on stdin/stdout.

        The read path was mocked away in every existing test -- only the
        parser was covered -- so the select swap could have broken
        silently. This runs it for real: process, pipe, thread, queue.
        """
        script = Path(temp_dir) / "codex-test-server.py"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    try:\n"
            "        msg = json.loads(line)\n"
            "    except ValueError:\n"
            "        continue\n"
            "    got = msg.get('id')\n"
            "    if got == 1:\n"
            "        print(json.dumps({'id': 1, 'result': {}}), flush=True)\n"
            "    elif got == 2:\n"
            f"        print(json.dumps({body!r}), flush=True)\n",
            encoding="utf-8")
        return [sys.executable, str(script)]

    def test_app_server_read_talks_to_a_real_process(self):
        response = {"id": 2, "result": {"rateLimits": {
            "limitId": "codex",
            "limitName": None,
            "primary": {"usedPercent": 62, "windowDurationMins": 10080,
                        "resetsAt": 1_900_000_000},
        }}}

        with tempfile.TemporaryDirectory() as temp_dir:
            executable = self._fake_app_server(temp_dir, response)
            with mock.patch.object(tokenserver, "_codex_app_server_command",
                                   return_value=executable):
                found = tokenserver._read_codex_app_server_limits(
                    timeout_s=20)

        self.assertEqual(found["codexWeekPct"], 62.0)
        self.assertEqual(found["codexWeekResetAt"], 1_900_000_000)

    def test_app_server_read_gives_up_when_the_process_says_nothing(self):
        """The deadline must hold without select: an app server that never
        answers must not hang the probe cycle."""
        with tempfile.TemporaryDirectory() as temp_dir:
            script = Path(temp_dir) / "codex"
            script.write_text(
                "#!/usr/bin/env python3\n"
                "import time\n"
                "time.sleep(30)\n", encoding="utf-8")
            script.chmod(0o755)

            with mock.patch.object(tokenserver, "_codex_app_server_command",
                                   return_value=str(script)):
                started = time.monotonic()
                found = tokenserver._read_codex_app_server_limits(
                    timeout_s=1)
                elapsed = time.monotonic() - started

        self.assertEqual(found, {})
        self.assertLess(elapsed, 10)

    def test_app_server_read_returns_when_the_process_dies_at_once(self):
        """The EOF sentinel: the stream closes at once, and the reader must
        return immediately instead of waiting out its whole deadline."""
        with tempfile.TemporaryDirectory() as temp_dir:
            script = Path(temp_dir) / "codex"
            script.write_text(
                "#!/usr/bin/env python3\n"
                "raise SystemExit(1)\n", encoding="utf-8")
            script.chmod(0o755)

            with mock.patch.object(tokenserver, "_codex_app_server_command",
                                   return_value=str(script)):
                started = time.monotonic()
                found = tokenserver._read_codex_app_server_limits(
                    timeout_s=20)
                elapsed = time.monotonic() - started

        self.assertEqual(found, {})
        self.assertLess(elapsed, 10)

    def test_app_server_rate_limit_maps_remaining_38_to_used_62(self):
        response = {
            "rateLimits": {
                "limitId": "codex",
                "limitName": None,
                "primary": {
                    "usedPercent": 62,
                    "windowDurationMins": 10080,
                    "resetsAt": 1_900_000_000,
                },
            },
            "rateLimitsByLimitId": {
                "codex": {
                    "limitId": "codex",
                    "limitName": None,
                    "primary": {
                        "usedPercent": 62,
                        "windowDurationMins": 10080,
                        "resetsAt": 1_900_000_000,
                    },
                },
                "codex_bengalfox": {
                    "limitId": "codex_bengalfox",
                    "limitName": "GPT-5.3-Codex-Spark",
                    "primary": {
                        "usedPercent": 0,
                        "windowDurationMins": 10080,
                        "resetsAt": 1_900_100_000,
                    },
                },
            },
        }

        found = tokenserver._parse_codex_rate_limits_response(
            response, observed_at=1_800_000_000,
            now_ts=1_800_000_000)

        self.assertEqual(found["codexWeekPct"], 62.0)
        self.assertEqual(found["codexWeekResetAt"], 1_900_000_000)
        self.assertFalse(found["codexWeekStale"])

    def test_refresh_prefers_live_app_server_over_stale_rollout(self):
        previous = (
            tokenserver._last_codex_limits,
            tokenserver._last_codex_read,
            tokenserver._codex_refreshing,
        )
        try:
            tokenserver._codex_refreshing = True
            with mock.patch.object(
                    tokenserver, "_read_codex_app_server_limits",
                    return_value={"codexWeekPct": 62.0}) as app_server, \
                    mock.patch.object(
                        tokenserver, "_scan_codex_limits",
                        return_value={"codexWeekPct": 58.0}):
                tokenserver._refresh_codex_limits()

            app_server.assert_called_once_with(
                timeout_s=tokenserver.CODEX_APP_SERVER_TIMEOUT_S)
            self.assertGreaterEqual(
                tokenserver.CODEX_APP_SERVER_TIMEOUT_S, 15)
            self.assertEqual(
                tokenserver._last_codex_limits["codexWeekPct"], 62.0)
        finally:
            (tokenserver._last_codex_limits,
             tokenserver._last_codex_read,
             tokenserver._codex_refreshing) = previous

    def test_latest_rate_limit_is_read_from_tail_without_read_text(self):
        rate_limits = self._limits(35.0)
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "rollout-large.jsonl"
            path.write_bytes(
                b'{"type":"noise"}\n' * 100_000 +
                json.dumps(self._event(rate_limits)).encode() + b"\n")

            with mock.patch.object(
                    Path, "read_text",
                    side_effect=AssertionError("full file read is forbidden")):
                found = tokenserver._read_latest_rate_limits(path)

        self.assertEqual(found, rate_limits)

    def test_reverse_scan_stops_at_configured_byte_limit(self):
        rate_limits = self._limits(35.0)
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "rollout-no-recent-limit.jsonl"
            path.write_bytes(
                json.dumps(self._event(rate_limits)).encode() + b"\n" +
                b'{"type":"noise"}\n' * 10_000)

            found = tokenserver._read_latest_rate_limits(
                path, block_size=4096, max_bytes=64 * 1024)

        self.assertIsNone(found)

    def test_reverse_scan_never_reads_more_than_one_mebibyte(self):
        rate_limits = self._limits(35.0)
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "rollout-bounded.jsonl"
            path.write_bytes(
                json.dumps(self._event(rate_limits)).encode() + b"\n" +
                b'{"type":"noise"}\n' * 80_000)

            found = tokenserver._read_latest_rate_limits(
                path, max_bytes=2 * tokenserver.CODEX_LIMIT_SCAN_BYTES)

        self.assertIsNone(found)

    def test_only_expected_rollout_event_envelope_is_accepted(self):
        limits = self._limits(46.0)
        impostors = [
            {"rate_limits": limits},
            {"type": "message", "payload": {"rate_limits": limits}},
            {"type": "event_msg", "payload": {
                "type": "message", "rate_limits": limits}},
            {"type": "event_msg", "payload": {
                "type": "token_count", "message": {
                    "rate_limits": limits}}},
            {"type": "event_msg", "payload": {
                "type": "token_count", "content": json.dumps({
                    "rate_limits": limits})}},
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "rollout.jsonl"
            path.write_text("".join(json.dumps(row) + "\n"
                                    for row in impostors))

            found = tokenserver._read_latest_rate_limits(path)

        self.assertIsNone(found)

    def test_missing_or_non_numeric_window_is_never_classified(self):
        for value in (None, "10080", True):
            limits = self._limits(46.0, window_minutes=value)
            if value is None:
                del limits["primary"]["window_minutes"]
            with self.subTest(value=value):
                self.assertIsNone(tokenserver._codex_general_observation(
                    limits, observed_at=1_800_000_000,
                    now_ts=1_800_000_000))

    def test_30_day_window_is_never_published_as_weekly(self):
        limits = self._limits(46.0, window_minutes=43200)

        self.assertIsNone(tokenserver._codex_general_observation(
            limits, observed_at=1_800_000_000,
            now_ts=1_800_000_000))

    def test_empty_limit_name_remains_general_weekly(self):
        observation = tokenserver._codex_general_observation(
            self._limits(46.0, name=""), observed_at=1_800_000_000,
            now_ts=1_800_000_000)

        self.assertEqual(observation["pct"], 46.0)

    def test_non_string_limit_name_is_unclassifiable(self):
        for value in (False, 0, [], {}):
            limits = self._limits(46.0)
            limits["limit_name"] = value
            with self.subTest(value=value):
                self.assertIsNone(tokenserver._codex_general_observation(
                    limits, observed_at=1_800_000_000,
                    now_ts=1_800_000_000))

    def test_newer_named_quota_does_not_hide_older_general_quota(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            older = root / "rollout-older.jsonl"
            newer = root / "rollout-newer.jsonl"
            older.write_text(json.dumps(self._event(
                self._limits(46.0), "2026-08-07T10:00:00Z")) + "\n")
            newer.write_text(json.dumps(self._event(self._limits(
                0.0, name="GPT-5.3-Codex-Spark", limit_id="spark"),
                "2026-08-07T11:00:00Z")) + "\n")
            os.utime(older, (100, 100))
            os.utime(newer, (200, 200))
            with mock.patch.object(tokenserver, "CODEX_SESSIONS", root), \
                    mock.patch.object(tokenserver.time, "time",
                                      return_value=1_800_000_000):
                found = tokenserver._scan_codex_limits()

        self.assertEqual(found["codexWeekPct"], 46.0)
        self.assertFalse(found["codexWeekStale"])

    def test_scan_searches_twenty_files_and_selects_newest_general(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for index in range(21):
                path = root / f"rollout-{index:02d}.jsonl"
                limits = self._limits(
                    61.0 if index == 18 else 0.0,
                    name=None if index == 18 else "named",
                    limit_id=f"id-{index}")
                path.write_text(json.dumps(self._event(
                    limits, f"2026-08-07T10:{index:02d}:00Z")) + "\n")
                os.utime(path, (index, index))
            with mock.patch.object(tokenserver, "CODEX_SESSIONS", root), \
                    mock.patch.object(tokenserver.time, "time",
                                      return_value=1_800_000_000), \
                    mock.patch.object(
                        tokenserver, "_read_codex_observations",
                        wraps=tokenserver._read_codex_observations) as read:
                found = tokenserver._scan_codex_limits()

        self.assertEqual(read.call_count, 20)
        self.assertEqual(found["codexWeekPct"], 61.0)

    def test_identity_is_hashed_and_raw_limit_id_is_not_returned(self):
        raw_identity = "synthetic-raw-limit-id"
        observation = tokenserver._codex_general_observation(
            self._limits(46.0, limit_id=raw_identity),
            observed_at=1_800_000_000, now_ts=1_800_000_000)

        serialized = json.dumps(observation)
        self.assertNotIn(raw_identity, serialized)
        self.assertRegex(observation["identity"], r"^[0-9a-f]{64}$")

        with tempfile.TemporaryDirectory() as temp_dir:
            cache_path = Path(temp_dir) / "quota.json"
            cache = QuotaCache(cache_path, now=lambda: 1_800_000_000)
            cache.put(CachedQuota(
                provider="codex", scope="general_weekly",
                identity=observation["identity"], pct=observation["pct"],
                reset_at=observation["reset_at"],
                observed_at=observation["observed_at"]))
            persisted = cache_path.read_text()

        self.assertNotIn(raw_identity, persisted)
        self.assertIn(observation["identity"], persisted)

    def test_codex_scan_refreshes_in_background_without_blocking(self):
        started = threading.Event()
        release = threading.Event()

        def slow_scan():
            started.set()
            release.wait(timeout=1)
            return {"codexWeekPct": 49.0}

        previous = (
            tokenserver._last_codex_limits,
            tokenserver._last_codex_read,
            tokenserver._codex_refreshing,
        )
        try:
            tokenserver._last_codex_limits = {"codexWeekPct": 48.0}
            tokenserver._last_codex_read = 0.0
            tokenserver._codex_refreshing = False
            with mock.patch.object(
                    tokenserver, "_read_codex_app_server_limits",
                    return_value={}), mock.patch.object(
                    tokenserver, "_scan_codex_limits",
                    side_effect=slow_scan):
                before = time.perf_counter()
                limits = tokenserver._read_codex_limits()
                elapsed = time.perf_counter() - before
                self.assertTrue(started.wait(timeout=0.2))
                self.assertLess(elapsed, 0.1)
                self.assertEqual(limits, {"codexWeekPct": 48.0})
                release.set()
                for _ in range(20):
                    if not tokenserver._codex_refreshing:
                        break
                    time.sleep(0.01)
                self.assertEqual(tokenserver._last_codex_limits,
                                 {"codexWeekPct": 49.0})
        finally:
            release.set()
            (tokenserver._last_codex_limits,
             tokenserver._last_codex_read,
             tokenserver._codex_refreshing) = previous


class IncrementalUsageLogTests(unittest.TestCase):
    def setUp(self):
        self.previous_cache = tokenserver._file_cache
        tokenserver._file_cache = {}

    def tearDown(self):
        tokenserver._file_cache = self.previous_cache

    @staticmethod
    def _line(message_id, tokens):
        return json.dumps({
            "timestamp": datetime.now().astimezone().isoformat(),
            "sessionId": "session-a",
            "requestId": f"request-{message_id}",
            "message": {
                "id": message_id,
                "usage": {"input_tokens": tokens},
            },
        }) + "\n"

    def test_growing_log_is_parsed_only_from_previous_end(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            projects = Path(temp_dir)
            path = projects / "session.jsonl"
            path.write_text(self._line("first", 5))
            first_size = path.stat().st_size
            first = tokenserver._compute(projects)

            with path.open("a") as output:
                output.write(self._line("second", 7))
            with mock.patch.object(
                    tokenserver, "_parse_file",
                    wraps=tokenserver._parse_file) as parse_file:
                second = tokenserver._compute(projects)

        self.assertEqual(first["dayTokens"], 5)
        self.assertEqual(second["dayTokens"], 12)
        self.assertEqual(parse_file.call_args.kwargs["start_offset"], first_size)

    def test_atomically_replaced_larger_log_is_reparsed_from_start(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            projects = Path(temp_dir)
            path = projects / "session.jsonl"
            path.write_text(self._line("old", 5))
            first = tokenserver._compute(projects)

            replacement = projects / "replacement.jsonl"
            replacement.write_text(
                self._line("new", 7) + '{"type":"noise"}\n' * 20)
            os.replace(replacement, path)
            with mock.patch.object(
                    tokenserver, "_parse_file",
                    wraps=tokenserver._parse_file) as parse_file:
                second = tokenserver._compute(projects)

        self.assertEqual(first["dayTokens"], 5)
        self.assertEqual(second["dayTokens"], 7)
        self.assertEqual(parse_file.call_args.kwargs["start_offset"], 0)

    def test_partial_last_line_is_completed_on_next_increment(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            projects = Path(temp_dir)
            path = projects / "session.jsonl"
            pending = self._line("second", 7)
            split_at = len(pending) // 2
            path.write_text(self._line("first", 5) + pending[:split_at])

            first = tokenserver._compute(projects)
            with path.open("a") as output:
                output.write(pending[split_at:])
            second = tokenserver._compute(projects)

        self.assertEqual(first["dayTokens"], 5)
        self.assertEqual(second["dayTokens"], 12)


class UsageSnapshotTests(unittest.TestCase):
    @staticmethod
    def _base():
        return {
            "v": 1,
            "dayTokens": 123,
            "dayTokensPerHour": 45,
            "daySessions": 2,
            "monthTokens": 678,
            "at": "2026-08-07T12:00:00+02:00",
        }

    def _snapshot(self, history, now_ts, claude=None, codex=None,
                  quota_cache=None):
        if quota_cache is None:
            with tempfile.TemporaryDirectory() as temp_dir, \
                    mock.patch.object(
                        tokenserver, "_persist_quota_records_async"):
                return self._snapshot(
                    history, now_ts, claude=claude, codex=codex,
                    quota_cache=QuotaCache(Path(temp_dir) / "quota.json",
                                           now=lambda: now_ts))
        with mock.patch.object(tokenserver, "_compute",
                               return_value=self._base()), \
                mock.patch.object(tokenserver, "get_limits",
                                  return_value=claude or {}), \
                mock.patch.object(tokenserver, "_read_codex_limits",
                                  return_value=codex or {}):
            # Seed a completed first scan: since issue #62 a None result
            # is answered with a placeholder while the scan runs in the
            # background, and these tests are about the quota fields.
            tokenserver._last_result = tokenserver._compute(Path("/unused"))
            tokenserver._last_computed = time.monotonic()
            return tokenserver.get_snapshot(
                Path("/unused"), history=history, now_ts=now_ts,
                quota_cache=quota_cache)

    @staticmethod
    def _live_claude(now_ts, pct=47.0):
        return {
            "weekPct": pct,
            "weekResetAt": int(now_ts + 300 * 60),
            "weekObservedAt": int(now_ts),
            "weekIdentity": tokenserver._quota_identity(
                "claude", "general_weekly"),
        }

    @staticmethod
    def _live_codex(now_ts, pct=35.0):
        return {
            "codexWeekPct": pct,
            "codexWeekResetAt": int(now_ts + 300 * 60),
            "codexWeekObservedAt": int(now_ts),
            "codexWeekIdentity": tokenserver._quota_identity(
                "codex", "general_weekly", "synthetic"),
        }

    def test_stale_usage_totals_refresh_in_background(self):
        started = threading.Event()
        release = threading.Event()
        old_base = self._base()
        new_base = dict(old_base, dayTokens=999)

        def slow_compute(_projects_dir, _max_tracker_store=None):
            started.set()
            release.wait(timeout=1)
            return new_base

        previous = (
            tokenserver._last_result,
            tokenserver._last_computed,
            tokenserver._snapshot_refreshing,
        )
        try:
            tokenserver._last_result = old_base
            tokenserver._last_computed = (
                time.monotonic() - tokenserver.RECOMPUTE_EVERY_S - 1)
            tokenserver._snapshot_refreshing = False
            with mock.patch.object(
                    tokenserver, "_compute", side_effect=slow_compute), \
                    mock.patch.object(tokenserver, "get_limits",
                                      return_value={}), \
                    mock.patch.object(tokenserver, "_read_codex_limits",
                                      return_value={}), \
                    tempfile.TemporaryDirectory() as temp_dir:
                before = time.perf_counter()
                snapshot = tokenserver.get_snapshot(
                    Path("/unused"), history=StubHistory(),
                    now_ts=1_800_000_000,
                    quota_cache=QuotaCache(
                        Path(temp_dir) / "quota.json"))
                elapsed = time.perf_counter() - before
                self.assertTrue(started.wait(timeout=0.2))
                self.assertLess(elapsed, 0.1)
                self.assertEqual(snapshot["dayTokens"], 123)
                release.set()
                for _ in range(20):
                    if not tokenserver._snapshot_refreshing:
                        break
                    time.sleep(0.01)
                self.assertEqual(tokenserver._last_result["dayTokens"], 999)
        finally:
            release.set()
            (tokenserver._last_result,
             tokenserver._last_computed,
             tokenserver._snapshot_refreshing) = previous

    def test_snapshot_emits_today_hour_deltas_and_real_forecasts(self):
        local_tz = datetime.now().astimezone().tzinfo
        now_ts = datetime(2026, 8, 7, 12, 0, tzinfo=local_tz).timestamp()
        week_reset = now_ts + 5 * 60 * 60
        session_reset = now_ts + 3 * 60 * 60
        with tempfile.TemporaryDirectory() as temp_dir:
            history = UsageHistory(Path(temp_dir) / "history.json")
            for provider, window, points, reset_at in (
                    ("claude", "week", ((40, -2), (43, -1)), week_reset),
                    ("claude", "model_week", ((70, -2), (71, -1)),
                     week_reset),
                    ("claude", "session", ((10, -1),), session_reset),
                    ("codex", "week", ((30, -2), (32, -1)), week_reset)):
                for pct, hours_ago in points:
                    history.record(provider, window, pct,
                                   reset_at=reset_at,
                                   at=now_ts + hours_ago * 60 * 60)

            snapshot = self._snapshot(
                history, now_ts,
                claude={
                    "sessionPct": 21.0,
                    "sessionResetMin": 180,
                    "sessionResetAt": int(session_reset),
                    "weekPct": 47.0,
                    "weekResetAt": int(week_reset),
                    "weekObservedAt": int(now_ts),
                    "weekIdentity": tokenserver._quota_identity(
                        "claude", "general_weekly"),
                    "modelPct": 73.0,
                    "modelResetAt": int(week_reset),
                    "modelObservedAt": int(now_ts),
                    "modelIdentity": tokenserver._quota_identity(
                        "claude", "model_weekly"),
                    "modelLabel": "FABLE · WEEK",
                },
                codex=self._live_codex(now_ts))

        self.assertEqual(snapshot["v"], 2)
        self.assertEqual(snapshot["dayTokens"], 123)
        self.assertEqual(snapshot["claudeWeekTodayDeltaPct"], 7.0)
        self.assertEqual(snapshot["claudeModelWeekTodayDeltaPct"], 3.0)
        self.assertEqual(snapshot["claudeSessionHourDeltaPct"], 11.0)
        self.assertEqual(snapshot["codexWeekTodayDeltaPct"], 5.0)
        self.assertEqual(snapshot["claudeForecastState"], "at_reset")
        self.assertIsInstance(snapshot["claudeForecastPctAtReset"], int)
        self.assertEqual(snapshot["codexForecastState"], "at_reset")

    def test_snapshot_exposes_live_pool_observation_times_for_relay_merge(self):
        now_ts = 1_800_000_000
        snapshot = self._snapshot(
            StubHistory(), now_ts,
            claude={
                "weekPct": 47.0,
                "weekResetAt": now_ts + 300 * 60,
                "weekObservedAt": now_ts - 3,
                "weekIdentity": tokenserver._quota_identity(
                    "claude", "general_weekly"),
                "modelPct": 73.0,
                "modelResetAt": now_ts + 300 * 60,
                "modelObservedAt": now_ts - 2,
                "modelIdentity": tokenserver._quota_identity(
                    "claude", "model_weekly"),
                "modelLabel": "FABLE · WEEK",
            },
            codex={
                "codexWeekPct": 35.0,
                "codexWeekResetAt": now_ts + 300 * 60,
                "codexWeekObservedAt": now_ts - 1,
                "codexWeekIdentity": tokenserver._quota_identity(
                    "codex", "general_weekly", "synthetic"),
            })

        self.assertEqual(snapshot["claudeWeekObservedAt"], now_ts - 3)
        self.assertEqual(snapshot["claudeModelWeekObservedAt"], now_ts - 2)
        self.assertEqual(snapshot["codexWeekObservedAt"], now_ts - 1)

    def test_snapshot_uses_fresh_local_claude_week_when_oauth_is_stale(self):
        now_ts = 1_800_000_000
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = QuotaCache(Path(temp_dir) / "quota.json",
                               now=lambda: now_ts)
            cache.put(CachedQuota(
                provider="claude", scope="general_weekly",
                identity="opaque-cache-identity", pct=13,
                reset_at=now_ts + 300 * 60, observed_at=now_ts - 300))
            cache.put(CachedQuota(
                provider="claude", scope="model_weekly",
                identity="opaque-model-identity", pct=10,
                reset_at=now_ts + 300 * 60, observed_at=now_ts - 300,
                label="FABLE · WEEK"))
            with mock.patch.object(
                    tokenserver, "_read_claude_plan_usage",
                    return_value={"session_pct": 7.0, "week_pct": 14.0,
                                  "observed_at": now_ts - 1}), \
                    mock.patch.object(
                        tokenserver, "_persist_quota_records_async"):
                snapshot = self._snapshot(
                    StubHistory(), now_ts, claude={}, quota_cache=cache)

        self.assertEqual(snapshot["claudeWeekPct"], 14.0)
        self.assertFalse(snapshot["claudeWeekStale"])
        self.assertEqual(snapshot["claudeWeekObservedAt"], now_ts - 1)
        self.assertTrue(snapshot["claudeModelWeekStale"])

    def test_snapshot_flattens_collecting_and_exhaustion_states(self):
        now_ts = 1_800_000_000
        history = StubHistory({
            "claude": Forecast(state="collecting"),
            "codex": Forecast(
                state="exhausts", exhausts_at=now_ts + 2 * 60 * 60,
                offset_minutes=-540),
        })

        snapshot = self._snapshot(
            history, now_ts,
            claude=self._live_claude(now_ts),
            codex=self._live_codex(now_ts))

        self.assertEqual(snapshot["claudeForecastState"], "collecting")
        self.assertIsNone(snapshot["claudeForecastPctAtReset"])
        self.assertEqual(snapshot["codexForecastState"], "exhausts")
        self.assertEqual(snapshot["codexForecastAt"], now_ts + 7200)
        self.assertEqual(snapshot["codexForecastOffsetMin"], -540)

    def test_snapshot_marks_forecast_unavailable_without_weekly_reset(self):
        snapshot = self._snapshot(
            StubHistory(), 1_800_000_000,
            claude={"weekPct": 47.0}, codex={})

        self.assertEqual(snapshot["claudeForecastState"], "unavailable")
        self.assertEqual(snapshot["codexForecastState"], "unavailable")
        self.assertIsNone(snapshot["claudeWeekTodayDeltaPct"])
        self.assertIsNone(snapshot["codexWeekTodayDeltaPct"])

    def test_snapshot_batches_all_quota_samples_into_one_atomic_write(self):
        now_ts = 1_800_000_000
        with tempfile.TemporaryDirectory() as temp_dir:
            history = UsageHistory(Path(temp_dir) / "history.json")
            cache = QuotaCache(Path(temp_dir) / "quota.json",
                               now=lambda: now_ts)
            cache_write = threading.Event()
            cache_write_count = 0

            def record_cache_write(_record):
                nonlocal cache_write_count
                cache_write_count += 1
                if cache_write_count == 3:
                    cache_write.set()
                return True

            with mock.patch(
                    "tools.tokenserver.usage_history.os.replace",
                    wraps=os.replace) as replace, \
                    mock.patch.object(
                        cache, "put", side_effect=record_cache_write):
                self._snapshot(
                    history, now_ts,
                    claude={
                        "sessionPct": 21.0,
                        "sessionResetAt": int(now_ts + 180 * 60),
                        "weekPct": 47.0,
                        "weekResetAt": int(now_ts + 300 * 60),
                        "weekObservedAt": int(now_ts),
                        "weekIdentity": tokenserver._quota_identity(
                            "claude", "general_weekly"),
                        "modelPct": 73.0,
                        "modelResetAt": int(now_ts + 300 * 60),
                        "modelObservedAt": int(now_ts),
                        "modelIdentity": tokenserver._quota_identity(
                            "claude", "model_weekly"),
                    },
                    codex=self._live_codex(now_ts), quota_cache=cache)
                self.assertTrue(cache_write.wait(timeout=1))

            replace.assert_called_once()
            self.assertEqual(len(history.records), 4)

    def test_default_history_path_is_under_vibepulse_application_support(self):
        with tempfile.TemporaryDirectory() as temp_dir, \
                mock.patch.object(Path, "home", return_value=Path(temp_dir)), \
                mock.patch.object(tokenserver, "_IS_WINDOWS", False):
            tokenserver._default_usage_history = None

            history = tokenserver._get_usage_history()

        self.assertEqual(
            history.path,
            Path(temp_dir) / "Library" / "Application Support" /
            "VibePulse" / "usage-history.json")
        tokenserver._default_usage_history = None

    def test_default_quota_cache_path_is_under_vibepulse_support(self):
        with tempfile.TemporaryDirectory() as temp_dir, \
                mock.patch.object(Path, "home", return_value=Path(temp_dir)), \
                mock.patch.object(tokenserver, "_IS_WINDOWS", False):
            tokenserver._default_quota_cache = None
            cache = tokenserver._get_quota_cache()

        self.assertEqual(
            cache.path,
            Path(temp_dir) / "Library" / "Application Support" /
            "VibePulse" / "quota-cache.json")
        tokenserver._default_quota_cache = None

    def test_named_only_codex_uses_cache_stale_and_without_cache_is_null(self):
        now_ts = 1_800_000_000
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = QuotaCache(Path(temp_dir) / "quota.json",
                               now=lambda: now_ts)
            cache.put(CachedQuota(
                provider="codex", scope="general_weekly",
                identity=tokenserver._quota_identity(
                    "codex", "general_weekly", "general"),
                pct=46.0, reset_at=now_ts + 3600,
                observed_at=now_ts - 60))
            stale = self._snapshot(
                StubHistory(), now_ts,
                codex={"codexNamedOnly": True}, quota_cache=cache)
            empty = self._snapshot(
                StubHistory(), now_ts,
                codex={"codexNamedOnly": True},
                quota_cache=QuotaCache(Path(temp_dir) / "empty.json",
                                       now=lambda: now_ts))

        self.assertEqual(stale["codexWeekPct"], 46.0)
        self.assertTrue(stale["codexWeekStale"])
        self.assertIsNone(empty["codexWeekPct"])
        self.assertFalse(empty["codexWeekStale"])

    def test_stale_cache_retains_pool_observation_times_for_relay_merge(self):
        now_ts = 1_800_000_000
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = QuotaCache(Path(temp_dir) / "quota.json",
                               now=lambda: now_ts)
            records = (
                CachedQuota(
                    provider="claude", scope="general_weekly",
                    identity=tokenserver._quota_identity(
                        "claude", "general_weekly"),
                    pct=47.0, reset_at=now_ts + 3600,
                    observed_at=now_ts - 30),
                CachedQuota(
                    provider="claude", scope="model_weekly",
                    identity=tokenserver._quota_identity(
                        "claude", "model_weekly"),
                    pct=73.0, reset_at=now_ts + 3600,
                    observed_at=now_ts - 20, label="FABLE · WEEK"),
                CachedQuota(
                    provider="codex", scope="general_weekly",
                    identity=tokenserver._quota_identity(
                        "codex", "general_weekly", "general"),
                    pct=35.0, reset_at=now_ts + 3600,
                    observed_at=now_ts - 10),
            )
            for record in records:
                cache.put(record)
            snapshot = self._snapshot(
                StubHistory(), now_ts, quota_cache=cache)

        self.assertEqual(snapshot["claudeWeekObservedAt"], now_ts - 30)
        self.assertEqual(snapshot["claudeModelWeekObservedAt"], now_ts - 20)
        self.assertEqual(snapshot["codexWeekObservedAt"], now_ts - 10)

    def test_success_then_failed_attempt_resolves_only_through_stale_cache(self):
        now_ts = 1_800_000_000
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = QuotaCache(Path(temp_dir) / "quota.json",
                               now=lambda: now_ts)
            original_put = cache.put
            persisted = threading.Event()

            def persist(record):
                result = original_put(record)
                if (record.provider == "codex" and
                        record.scope == "general_weekly"):
                    persisted.set()
                return result

            with mock.patch.object(cache, "put", side_effect=persist):
                fresh = self._snapshot(
                    StubHistory(), now_ts,
                    claude=self._live_claude(now_ts),
                    codex=self._live_codex(now_ts), quota_cache=cache)
                self.assertTrue(persisted.wait(timeout=1))
            stale = self._snapshot(
                StubHistory(), now_ts + 60,
                claude={}, codex={}, quota_cache=cache)

        self.assertFalse(fresh["claudeWeekStale"])
        self.assertFalse(fresh["codexWeekStale"])
        self.assertTrue(stale["claudeWeekStale"])
        self.assertTrue(stale["codexWeekStale"])

    def test_slow_cache_put_does_not_block_snapshot_and_is_single_flight(self):
        now_ts = 1_800_000_000
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = QuotaCache(Path(temp_dir) / "quota.json",
                               now=lambda: now_ts)
            write_started = threading.Event()
            release_write = threading.Event()
            snapshot_returned = threading.Event()
            created_threads = []
            real_thread = threading.Thread

            def slow_put(_record):
                write_started.set()
                release_write.wait(timeout=2)
                return True

            def make_thread(*args, **kwargs):
                thread = real_thread(*args, **kwargs)
                created_threads.append(thread)
                return thread

            def serve():
                self._snapshot(
                    StubHistory(), now_ts,
                    claude=self._live_claude(now_ts), quota_cache=cache)
                snapshot_returned.set()

            with mock.patch.object(cache, "put", side_effect=slow_put), \
                    mock.patch.object(tokenserver.threading, "Thread",
                                      side_effect=make_thread):
                caller = real_thread(target=serve)
                caller.start()
                self.assertTrue(write_started.wait(timeout=1))
                self.assertTrue(snapshot_returned.wait(timeout=0.2))
                for offset in range(1, 6):
                    self._snapshot(
                        StubHistory(), now_ts + offset,
                        claude=self._live_claude(now_ts + offset,
                                                 pct=47.0 + offset),
                        quota_cache=cache)
                self.assertEqual(len(created_threads), 1)
                release_write.set()
                caller.join(timeout=1)
                created_threads[0].join(timeout=1)

    def test_unchanged_live_snapshot_does_not_replace_cache_again(self):
        now_ts = 1_800_000_000
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = QuotaCache(Path(temp_dir) / "quota.json",
                               now=lambda: now_ts)
            first_put = threading.Event()
            original_put = cache.put

            def persist(record):
                result = original_put(record)
                first_put.set()
                return result

            with mock.patch.object(cache, "put", side_effect=persist):
                self._snapshot(
                    StubHistory(), now_ts,
                    claude=self._live_claude(now_ts), quota_cache=cache)
                self.assertTrue(first_put.wait(timeout=1))
            with mock.patch(
                    "tools.tokenserver.quota_cache.os.replace",
                    wraps=os.replace) as replace:
                self._snapshot(
                    StubHistory(), now_ts,
                    claude=self._live_claude(now_ts), quota_cache=cache)

            self.assertEqual(replace.call_count, 0)

    def test_changed_live_observation_is_eventually_cached_for_failure(self):
        now_ts = 1_800_000_000
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "quota.json"
            cache = QuotaCache(path, now=lambda: now_ts)
            original_put = cache.put
            changed_persisted = threading.Event()

            def persist(record):
                result = original_put(record)
                if record.pct == 48.0:
                    changed_persisted.set()
                return result

            with mock.patch.object(cache, "put", side_effect=persist):
                self._snapshot(
                    StubHistory(), now_ts,
                    claude=self._live_claude(now_ts), quota_cache=cache)
                self._snapshot(
                    StubHistory(), now_ts + 60,
                    claude=self._live_claude(now_ts + 60, pct=48.0),
                    quota_cache=cache)
                self.assertTrue(changed_persisted.wait(timeout=1))

            stale = self._snapshot(
                StubHistory(), now_ts + 120, claude={}, quota_cache=cache)

        self.assertEqual(stale["claudeWeekPct"], 48.0)
        self.assertTrue(stale["claudeWeekStale"])

    def test_failed_async_cache_write_retries_unchanged_observation(self):
        now_ts = 1_800_000_000
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = QuotaCache(Path(temp_dir) / "quota.json",
                               now=lambda: now_ts)
            original_put = cache.put
            first_failed = threading.Event()
            retry_persisted = threading.Event()
            attempts = 0
            workers = []
            real_thread = threading.Thread

            def flaky_put(record):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    first_failed.set()
                    return False
                result = original_put(record)
                retry_persisted.set()
                return result

            def make_thread(*args, **kwargs):
                thread = real_thread(*args, **kwargs)
                workers.append(thread)
                return thread

            with mock.patch.object(cache, "put", side_effect=flaky_put), \
                    mock.patch.object(tokenserver.threading, "Thread",
                                      side_effect=make_thread):
                self._snapshot(
                    StubHistory(), now_ts,
                    claude=self._live_claude(now_ts), quota_cache=cache)
                self.assertTrue(first_failed.wait(timeout=1))
                workers[0].join(timeout=1)
                self._snapshot(
                    StubHistory(), now_ts,
                    claude=self._live_claude(now_ts), quota_cache=cache)
                self.assertTrue(retry_persisted.wait(timeout=1))
                workers[1].join(timeout=1)

            stale = self._snapshot(
                StubHistory(), now_ts + 60, claude={}, quota_cache=cache)

        self.assertEqual(attempts, 2)
        self.assertEqual(stale["claudeWeekPct"], 47.0)
        self.assertTrue(stale["claudeWeekStale"])

    def test_cache_lock_held_by_writer_does_not_block_changed_snapshot(self):
        now_ts = 1_800_000_000
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = QuotaCache(Path(temp_dir) / "quota.json",
                               now=lambda: now_ts)
            lock_held = threading.Event()
            release_lock = threading.Event()
            snapshot_returned = threading.Event()
            workers = []
            real_thread = threading.Thread

            def hold_cache_lock():
                with cache._lock:
                    lock_held.set()
                    release_lock.wait(timeout=2)

            def make_thread(*args, **kwargs):
                thread = real_thread(*args, **kwargs)
                workers.append(thread)
                return thread

            def serve_changed():
                claude = self._live_claude(now_ts + 60, pct=48.0)
                claude.update({
                    "modelPct": 73.0,
                    "modelResetAt": int(now_ts + 360 * 60),
                    "modelObservedAt": int(now_ts + 60),
                    "modelIdentity": tokenserver._quota_identity(
                        "claude", "model_weekly"),
                })
                self._snapshot(
                    StubHistory(), now_ts + 60,
                    claude=claude,
                    codex=self._live_codex(now_ts + 60, pct=36.0),
                    quota_cache=cache)
                snapshot_returned.set()

            holder = real_thread(target=hold_cache_lock)
            holder.start()
            self.assertTrue(lock_held.wait(timeout=1))
            try:
                with mock.patch.object(tokenserver.threading, "Thread",
                                       side_effect=make_thread):
                    caller = real_thread(target=serve_changed)
                    caller.start()
                    returned_without_cache_lock = snapshot_returned.wait(
                        timeout=0.2)
            finally:
                release_lock.set()
            holder.join(timeout=1)
            caller.join(timeout=1)
            for worker in workers:
                worker.join(timeout=1)
            self.assertTrue(returned_without_cache_lock)

    def test_missing_snapshot_reads_stale_while_cache_lock_is_held(self):
        now_ts = 1_800_000_000
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = QuotaCache(Path(temp_dir) / "quota.json",
                               now=lambda: now_ts)
            cache.put(CachedQuota(
                provider="claude", scope="general_weekly",
                identity=tokenserver._quota_identity(
                    "claude", "general_weekly"), pct=47.0,
                reset_at=now_ts + 3600, observed_at=now_ts - 60))
            returned = threading.Event()
            result = []

            def serve_missing():
                result.append(self._snapshot(
                    StubHistory(), now_ts, claude={}, codex={},
                    quota_cache=cache))
                returned.set()

            with cache._lock:
                caller = threading.Thread(target=serve_missing)
                caller.start()
                returned_without_writer_lock = returned.wait(timeout=0.2)
            caller.join(timeout=1)

        self.assertTrue(returned_without_writer_lock)
        self.assertEqual(result[0]["claudeWeekPct"], 47.0)
        self.assertTrue(result[0]["claudeWeekStale"])

    def test_mixed_snapshot_reads_stale_while_cache_lock_is_held(self):
        now_ts = 1_800_000_000
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = QuotaCache(Path(temp_dir) / "quota.json",
                               now=lambda: now_ts)
            cache.put(CachedQuota(
                provider="codex", scope="general_weekly",
                identity=tokenserver._quota_identity(
                    "codex", "general_weekly", "synthetic"), pct=35.0,
                reset_at=now_ts + 3600, observed_at=now_ts - 60))
            returned = threading.Event()
            result = []

            def serve_mixed():
                result.append(self._snapshot(
                    StubHistory(), now_ts,
                    claude=self._live_claude(now_ts), codex={},
                    quota_cache=cache))
                returned.set()

            with mock.patch.object(
                    tokenserver, "_persist_quota_records_async"):
                with cache._lock:
                    caller = threading.Thread(target=serve_mixed)
                    caller.start()
                    returned_without_writer_lock = returned.wait(timeout=0.2)
                caller.join(timeout=1)

        self.assertTrue(returned_without_writer_lock)
        self.assertEqual(result[0]["claudeWeekPct"], 47.0)
        self.assertFalse(result[0]["claudeWeekStale"])
        self.assertEqual(result[0]["codexWeekPct"], 35.0)
        self.assertTrue(result[0]["codexWeekStale"])

    def test_restart_cache_expires_exactly_and_reset_minutes_decrease(self):
        now_ts = 1_800_000_000
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "quota.json"
            first_cache = QuotaCache(path, now=lambda: now_ts)
            first_cache.put(CachedQuota(
                provider="claude", scope="general_weekly",
                identity=tokenserver._quota_identity(
                    "claude", "general_weekly"), pct=47.0,
                reset_at=now_ts + 120, observed_at=now_ts))
            restarted = QuotaCache(path, now=lambda: now_ts)
            first = self._snapshot(
                StubHistory(), now_ts, quota_cache=restarted)
            later = self._snapshot(
                StubHistory(), now_ts + 60, quota_cache=restarted)
            expired = self._snapshot(
                StubHistory(), now_ts + 120, quota_cache=restarted)

        self.assertEqual(first["claudeWeekResetMin"], 2)
        self.assertEqual(later["claudeWeekResetMin"], 1)
        self.assertIsNone(expired["claudeWeekPct"])
        self.assertIsNone(expired["claudeWeekResetMin"])
        self.assertFalse(expired["claudeWeekStale"])

    def test_stale_cache_is_not_recorded_or_used_for_forecast(self):
        now_ts = 1_800_000_000
        history = StubHistory()
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = QuotaCache(Path(temp_dir) / "quota.json",
                               now=lambda: now_ts)
            cache.put(CachedQuota(
                provider="claude", scope="general_weekly",
                identity=tokenserver._quota_identity(
                    "claude", "general_weekly"), pct=47.0,
                reset_at=now_ts + 3600, observed_at=now_ts - 60))
            snapshot = self._snapshot(
                history, now_ts, claude={}, codex={}, quota_cache=cache)

        self.assertEqual(history.record_calls, [])
        self.assertIsNone(snapshot["claudeWeekTodayDeltaPct"])
        self.assertEqual(snapshot["claudeForecastState"], "unavailable")

    def test_optional_stale_flags_are_false_when_percent_is_missing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            snapshot = self._snapshot(
                StubHistory(), 1_800_000_000,
                quota_cache=QuotaCache(Path(temp_dir) / "quota.json"))

        self.assertFalse(snapshot["claudeWeekStale"])
        self.assertFalse(snapshot["claudeModelWeekStale"])
        self.assertFalse(snapshot["codexWeekStale"])


class JsonBodyReadSafetyTests(unittest.TestCase):
    class StubConnection:
        def __init__(self, timeout=7.0):
            self.timeout = timeout
            self.set_calls = []

        def gettimeout(self):
            return self.timeout

        def settimeout(self, value):
            self.timeout = value
            self.set_calls.append(value)

    def handler(self, raw, advertised=None):
        handler = tokenserver.Handler.__new__(tokenserver.Handler)
        handler.headers = {
            "Content-Length": str(len(raw) if advertised is None else
                                  advertised),
        }
        handler.rfile = io.BytesIO(raw)
        handler.connection = self.StubConnection()
        handler.json_body_timeout_s = 0.25
        return handler

    def test_incomplete_framing_is_not_parsed_as_a_complete_object(self):
        handler = self.handler(b"{}", advertised=100)

        self.assertIsNone(handler._read_json_body())

    def test_body_read_sets_a_short_deadline_then_restores_socket_timeout(self):
        class TimedOutReader:
            def read(self, _length):
                raise TimeoutError("slow peer")

        handler = self.handler(b"{}")
        handler.rfile = TimedOutReader()

        self.assertIsNone(handler._read_json_body())
        self.assertEqual(handler.connection.set_calls, [0.25, 7.0])

    def test_deep_and_huge_integer_json_are_bounded_failures(self):
        adversarial = (
            b"[" * 10000 + b"0" + b"]" * 10000,
            b'{"value":' + b"9" * 5000 + b"}",
        )
        for raw in adversarial:
            with self.subTest(size=len(raw)):
                handler = self.handler(raw)
                try:
                    result = handler._read_json_body()
                except (RecursionError, ValueError) as exc:
                    self.fail(f"JSON parser exception escaped: {exc}")
                self.assertIsNone(result)


class BoundedHTTPServerTests(unittest.TestCase):
    def test_busy_rejection_drains_request_before_graceful_close(self):
        events = []

        class BusySocket:
            def settimeout(self, timeout):
                events.append(("timeout", timeout))

            def recv(self, size):
                events.append(("recv", size))
                return b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n"

            def sendall(self, response):
                events.append(("send", response))

            def shutdown(self, direction):
                events.append(("shutdown", direction))

        tokenserver.BoundedThreadingHTTPServer._reject_busy(BusySocket())

        self.assertEqual(events[0][0], "timeout")
        self.assertEqual(events[1][0], "recv")
        self.assertEqual(events[2][0], "send")
        self.assertIn(b"503 Service Unavailable", events[2][1])
        self.assertEqual(events[3], ("shutdown", socket.SHUT_WR))

    def test_worker_cap_rejects_promptly_then_recovers_after_completion(self):
        release = threading.Event()
        both_entered = threading.Event()
        state_lock = threading.Lock()
        state = {"active": 0, "peak": 0}

        class BlockingHandler(BaseHTTPRequestHandler):
            def do_GET(inner_self):
                with state_lock:
                    state["active"] += 1
                    state["peak"] = max(state["peak"], state["active"])
                    if state["active"] == 2:
                        both_entered.set()
                try:
                    release.wait(timeout=5)
                    inner_self.send_response(200)
                    inner_self.send_header("Content-Length", "0")
                    inner_self.end_headers()
                finally:
                    with state_lock:
                        state["active"] -= 1

            def log_message(self, _format, *args):
                del args

        server = tokenserver.BoundedThreadingHTTPServer(
            ("127.0.0.1", 0), BlockingHandler, max_workers=2)
        server_thread = threading.Thread(
            target=lambda: server.serve_forever(poll_interval=0.02),
            daemon=True)
        server_thread.start()

        def request():
            connection = http.client.HTTPConnection(
                "127.0.0.1", server.server_address[1], timeout=2)
            try:
                connection.request("GET", "/")
                response = connection.getresponse()
                response.read()
                return response.status
            finally:
                connection.close()

        results = []
        workers = [threading.Thread(
            target=lambda: results.append(request()), daemon=True)
            for _ in range(2)]
        try:
            for worker in workers:
                worker.start()
            self.assertTrue(both_entered.wait(timeout=2))

            self.assertEqual(request(), 503)
            self.assertEqual(state["peak"], 2)

            release.set()
            for worker in workers:
                worker.join(timeout=2)
            self.assertEqual(sorted(results), [200, 200])
            deadline = time.monotonic() + 2
            while not server._worker_slots.acquire(blocking=False):
                self.assertLess(time.monotonic(), deadline)
                threading.Event().wait(0.01)
            server._worker_slots.release()
            self.assertEqual(request(), 200)
        finally:
            release.set()
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=2)

    def test_thread_start_failure_releases_its_worker_slot(self):
        server = tokenserver.BoundedThreadingHTTPServer(
            ("127.0.0.1", 0), BaseHTTPRequestHandler, max_workers=1)
        server_side, client_side = socket.socketpair()
        try:
            with mock.patch(
                    "socketserver.threading.Thread.start",
                    side_effect=RuntimeError("thread start failed")):
                with self.assertRaisesRegex(RuntimeError, "thread start"):
                    server.process_request(server_side, ("127.0.0.1", 1))

            self.assertTrue(server._worker_slots.acquire(blocking=False))
            server._worker_slots.release()
            self.assertTrue(server.daemon_threads)
            self.assertFalse(server.block_on_close)
        finally:
            server_side.close()
            client_side.close()
            server.server_close()

    def test_default_capacity_leaves_headroom_above_held_hook_limit(self):
        server = tokenserver.BoundedThreadingHTTPServer(
            ("127.0.0.1", 0), BaseHTTPRequestHandler)
        try:
            self.assertGreaterEqual(
                server.max_workers,
                tokenserver.interactions.MAX_PENDING + 16)
            self.assertIn(
                "srv = BoundedThreadingHTTPServer(",
                inspect.getsource(tokenserver.main))
        finally:
            server.server_close()


class HandlerPrivacyTests(unittest.TestCase):
    def _handler(self, path):
        handler = tokenserver.Handler.__new__(tokenserver.Handler)
        handler.path = path
        handler.projects_dir = Path("/private/source/path")
        handler.agent_status = mock.Mock()
        handler._send = mock.Mock()
        return handler

    def test_tokens_error_is_sanitized_but_cause_reaches_the_local_log(self):
        handler = self._handler("/api/tokens")
        with mock.patch.object(
                tokenserver, "get_snapshot",
                side_effect=RuntimeError("/private/source/path secret")), \
                self.assertLogs("tokenserver", level="ERROR") as captured:
            handler.do_GET()

        # Over the LAN: only the contract's sanitized form. In the local
        # log: the whole cause -- a silent 500 is how server errors stayed
        # invisible.
        handler._send.assert_called_once_with(
            500, {"error": "internal server error"})
        self.assertIn("/private/source/path secret",
                      "\n".join(captured.output))

    def test_root_diagnostics_contain_names_but_no_header_values_or_body(self):
        handler = self._handler("/")
        with mock.patch.object(tokenserver, "_claude_oauth_probe_enabled", True), \
                mock.patch.object(tokenserver, "_probe_status", "http_401"), \
                mock.patch.object(tokenserver, "_claude_plan_usage_status",
                                  "fresh_applied"), \
                mock.patch.object(tokenserver, "_claude_credential", {
                    "status": "expiring", "expiresInMin": 17}), \
                mock.patch.object(tokenserver, "_probe_headers", [
                    "anthropic-ratelimit-unified-7d-utilization"]), \
                mock.patch.object(tokenserver, "_probe_unknown_buckets", [
                    "7d_haiku"]):
            handler.do_GET()

        payload = handler._send.call_args.args[1]
        serialized = json.dumps(payload)
        self.assertNotIn("response body", serialized)
        self.assertEqual(payload["ratelimitHeaders"], [
            "anthropic-ratelimit-unified-7d-utilization"])
        self.assertEqual(payload["unknownRateLimitBuckets"], ["7d_haiku"])
        self.assertEqual(payload["claudeLocalUsage"], "fresh_applied")
        self.assertEqual(payload["claudeStatusline"]["account"],
                         "assumed-single")
        self.assertIsInstance(payload["quotaRegressions"], list)
        for key in ("status", "ageS", "claudeCodeVersion", "bridged"):
            self.assertIn(key, payload["claudeStatusline"])
        self.assertEqual(payload["claudeCredential"], {
            "status": "expiring", "expiresInMin": 17})
        # OBS-18: the backoff state rides beside the status string.
        for key in ("claudeProbeStreak", "claudeProbeIntervalS",
                    "claudeProbeCooldownLeftS", "claudeProbeAgeS"):
            self.assertIn(key, payload)

    def test_root_diagnostics_report_only_safe_interaction_switches(self):
        handler = self._handler("/")
        saved = (
            tokenserver.Handler.claude_interactions,
            tokenserver.Handler.codex_interactions,
            tokenserver.Handler.interaction_detail,
            getattr(tokenserver.Handler, "legacy_claude_panel_v1", False),
            getattr(tokenserver.Handler, "interaction_relay_status", "off"),
            getattr(tokenserver.Handler, "interaction_relay_reason", None),
            getattr(tokenserver.Handler, "agent_status_relay_status", "off"),
            getattr(tokenserver.Handler, "agent_status_relay_reason", None),
            tokenserver.Handler.panel_poll_candidate_host,
            tokenserver.Handler.panel_poll_candidate_at,
            tokenserver.Handler.panel_poll_candidate_count,
            tokenserver.Handler.panel_last_seen_at,
            tokenserver.Handler.panel_last_seen_route,
            tokenserver.Handler.panel_last_http_stall_recovery_boot,
        )
        self.addCleanup(setattr, tokenserver.Handler,
                        "claude_interactions", saved[0])
        self.addCleanup(setattr, tokenserver.Handler,
                        "codex_interactions", saved[1])
        self.addCleanup(setattr, tokenserver.Handler,
                        "interaction_detail", saved[2])
        self.addCleanup(setattr, tokenserver.Handler,
                        "legacy_claude_panel_v1", saved[3])
        self.addCleanup(setattr, tokenserver.Handler,
                        "interaction_relay_status", saved[4])
        self.addCleanup(setattr, tokenserver.Handler,
                        "interaction_relay_reason", saved[5])
        self.addCleanup(setattr, tokenserver.Handler,
                        "agent_status_relay_status", saved[6])
        self.addCleanup(setattr, tokenserver.Handler,
                        "agent_status_relay_reason", saved[7])
        self.addCleanup(setattr, tokenserver.Handler,
                        "panel_poll_candidate_host", saved[8])
        self.addCleanup(setattr, tokenserver.Handler,
                        "panel_poll_candidate_at", saved[9])
        self.addCleanup(setattr, tokenserver.Handler,
                        "panel_poll_candidate_count", saved[10])
        self.addCleanup(setattr, tokenserver.Handler,
                        "panel_last_seen_at", saved[11])
        self.addCleanup(setattr, tokenserver.Handler,
                        "panel_last_seen_route", saved[12])
        self.addCleanup(setattr, tokenserver.Handler,
                        "panel_last_http_stall_recovery_boot", saved[13])
        tokenserver.Handler.claude_interactions = False
        tokenserver.Handler.codex_interactions = True
        tokenserver.Handler.interaction_detail = True
        tokenserver.Handler.legacy_claude_panel_v1 = True
        tokenserver.Handler.interaction_relay_status = "off"
        tokenserver.Handler.interaction_relay_reason = None
        tokenserver.Handler.agent_status_relay_status = "off"
        tokenserver.Handler.agent_status_relay_reason = None
        tokenserver.Handler.panel_poll_candidate_host = None
        tokenserver.Handler.panel_poll_candidate_at = None
        tokenserver.Handler.panel_poll_candidate_count = 0
        tokenserver.Handler.panel_last_seen_at = None
        tokenserver.Handler.panel_last_seen_route = None
        tokenserver.Handler.panel_last_http_stall_recovery_boot = False

        handler.do_GET()

        payload = handler._send.call_args.args[1]
        self.assertEqual(payload["interactions"], {
            "claude": False,
            "codex": True,
            "detail": True,
            "legacyClaudePanelV1": True,
            "relay": {"status": "off"},
            "agentStatusRelay": {"status": "off"},
            "panel": {"status": "waiting"},
            "transport": "lan",
        })
        serialized = json.dumps(payload["interactions"])
        self.assertNotIn("secret", serialized.lower())
        self.assertNotIn("key", serialized.lower())

    def test_root_reports_ready_or_generic_relay_failure_without_values(self):
        handler = self._handler("/")
        saved = (
            getattr(tokenserver.Handler, "interaction_relay_status", "off"),
            getattr(tokenserver.Handler, "interaction_relay_reason", None),
        )
        self.addCleanup(setattr, tokenserver.Handler,
                        "interaction_relay_status", saved[0])
        self.addCleanup(setattr, tokenserver.Handler,
                        "interaction_relay_reason", saved[1])

        tokenserver.Handler.interaction_relay_status = "ready"
        tokenserver.Handler.interaction_relay_reason = None
        ready = handler._root_payload()["interactions"]
        self.assertEqual(ready["relay"], {"status": "ready"})
        self.assertEqual(ready["transport"], "lan+encrypted-relay")

        tokenserver.Handler.interaction_relay_status = "disabled"
        tokenserver.Handler.interaction_relay_reason = "mac-token-missing"
        disabled = handler._root_payload()["interactions"]
        self.assertEqual(disabled["relay"], {
            "status": "disabled", "reason": "mac-token-missing"})
        self.assertEqual(disabled["transport"], "lan")


class PanelStartupHealthTests(unittest.TestCase):
    def setUp(self):
        self.cls = tokenserver.Handler
        self.saved = (
            self.cls.panel_poll_candidate_host,
            self.cls.panel_poll_candidate_at,
            self.cls.panel_poll_candidate_count,
            self.cls.panel_last_seen_at,
            self.cls.panel_last_seen_route,
            self.cls.panel_last_http_stall_recovery_boot,
        )
        self.cls.panel_poll_candidate_host = None
        self.cls.panel_poll_candidate_at = None
        self.cls.panel_poll_candidate_count = 0
        self.cls.panel_last_seen_at = None
        self.cls.panel_last_seen_route = None
        self.cls.panel_last_http_stall_recovery_boot = False
        self.addCleanup(self._restore)

    def _restore(self):
        (self.cls.panel_poll_candidate_host,
         self.cls.panel_poll_candidate_at,
         self.cls.panel_poll_candidate_count,
         self.cls.panel_last_seen_at,
         self.cls.panel_last_seen_route,
         self.cls.panel_last_http_stall_recovery_boot) = self.saved

    @staticmethod
    def _handler(host):
        handler = tokenserver.Handler.__new__(tokenserver.Handler)
        handler.client_address = (host, 12345)
        handler.path = "/api/agent-status"
        handler.headers = mock.Mock()
        handler.headers.get_all.return_value = []
        return handler

    def test_two_lan_grok_previews_do_not_mark_panel_ready(self):
        handler = self._handler("192.0.2.40")
        handler.path = "/api/grok"
        handler.grok_monitor = None
        with mock.patch.object(handler, "_reply") as reply:
            handler.do_GET()
            handler.do_GET()
        self.assertEqual(reply.call_count, 2)
        self.assertEqual(handler._panel_health_snapshot(), {"status": "waiting"})
        self.assertEqual(self.cls.panel_poll_candidate_count, 0)

    def test_two_close_panel_polls_turn_health_ready_without_exposing_ip(self):
        handler = self._handler("192.0.2.40")
        with mock.patch.object(tokenserver.time, "monotonic",
                               side_effect=(100.0, 101.0, 102.0, 103.0)):
            handler._record_panel_poll()
            self.assertEqual(handler._panel_health_snapshot(), {
                "status": "waiting"})
            with self.assertLogs("tokenserver", level="INFO") as captured:
                handler._record_panel_poll()
            snapshot = handler._panel_health_snapshot()
        self.assertEqual(snapshot, {
            "status": "ready", "ageS": 1,
            "route": "/api/agent-status",
            "httpStallRecoveryBoot": False})
        self.assertIn("panel contact READY", "\n".join(captured.output))
        self.assertNotIn("192.0.2.40", json.dumps(snapshot))

    def test_loopback_or_one_lan_request_cannot_claim_panel_ready(self):
        loopback = self._handler("127.0.0.1")
        lan = self._handler("192.0.2.41")
        with mock.patch.object(tokenserver.time, "monotonic",
                               side_effect=(100.0, 101.0, 102.0)):
            loopback._record_panel_poll()
            lan._record_panel_poll()
            snapshot = lan._panel_health_snapshot()
        self.assertEqual(snapshot, {"status": "waiting"})

    def test_recent_proof_expires_instead_of_staying_green(self):
        self.cls.panel_last_seen_at = 100.0
        self.cls.panel_last_seen_route = "/api/tokens"
        with mock.patch.object(tokenserver.time, "monotonic", return_value=116.0):
            self.assertEqual(self.cls._panel_health_snapshot(), {
                "status": "stale", "ageS": 16, "route": "/api/tokens",
                "httpStallRecoveryBoot": False})

    def test_recovery_boot_header_is_content_free_and_requires_exact_value(self):
        handler = self._handler("192.0.2.42")
        handler.headers.get_all.return_value = ["http-stall-v1"]
        with mock.patch.object(tokenserver.time, "monotonic",
                               side_effect=(100.0, 101.0, 102.0)):
            handler._record_panel_poll()
            handler._record_panel_poll()
            snapshot = handler._panel_health_snapshot()
        self.assertEqual(snapshot["httpStallRecoveryBoot"], True)
        self.assertNotIn("192.0.2.42", json.dumps(snapshot))

        self.cls.panel_poll_candidate_count = 0
        self.cls.panel_last_seen_at = None
        handler.headers.get_all.return_value = ["http-stall-v1", "forged"]
        with mock.patch.object(tokenserver.time, "monotonic",
                               side_effect=(200.0, 201.0, 202.0)):
            handler._record_panel_poll()
            handler._record_panel_poll()
            snapshot = handler._panel_health_snapshot()
        self.assertFalse(snapshot["httpStallRecoveryBoot"])


class HandlerErrorLoggingTests(unittest.TestCase):
    """The 500 contract plus logging: errors must show locally, never on
    the LAN, and a vanished client is not a server error."""

    def _handler(self, path):
        handler = tokenserver.Handler.__new__(tokenserver.Handler)
        handler.path = path
        handler.projects_dir = Path("/private/source/path")
        handler.agent_status = mock.Mock()
        handler.client_address = ("127.0.0.1", 4711)
        handler._send = mock.Mock()
        return handler

    def test_agent_status_route_keeps_the_error_contract(self):
        # The route lacked try/except: an error leaked as a raw traceback
        # over HTTP instead of the contract's {"error": ...}.
        handler = self._handler("/api/agent-status")
        handler.agent_status.snapshot.side_effect = RuntimeError("trasig")
        with self.assertLogs("tokenserver", level="ERROR") as captured:
            handler.do_GET()

        handler._send.assert_called_once_with(
            500, {"error": "internal server error"})
        self.assertIn("trasig", "\n".join(captured.output))

    def test_client_disconnect_is_quiet_and_not_a_500(self):
        handler = self._handler("/api/agent-status")
        handler.agent_status.snapshot.return_value = {"v": 1}
        handler._send.side_effect = BrokenPipeError()
        with self.assertNoLogs("tokenserver"):
            handler.do_GET()

        handler._send.assert_called_once()  # no 500 attempt at a corpse

    def test_producer_connection_error_is_a_server_error_not_a_disconnect(self):
        # A ConnectionError FROM the producer is a server error and must
        # log + 500 -- only during the response write does it mean the
        # client died.
        handler = self._handler("/api/agent-status")
        handler.agent_status.snapshot.side_effect = ConnectionError("inuti")
        with self.assertLogs("tokenserver", level="ERROR") as captured:
            handler.do_GET()

        handler._send.assert_called_once_with(
            500, {"error": "internal server error"})
        self.assertIn("inuti", "\n".join(captured.output))

    def test_unwritable_payload_logs_and_falls_back_to_500(self):
        handler = self._handler("/api/agent-status")
        handler.agent_status.snapshot.return_value = {"v": 1}
        handler._send.side_effect = [TypeError("oserialiserbar"), None]
        with self.assertLogs("tokenserver", level="ERROR") as captured:
            handler.do_GET()

        self.assertEqual(handler._send.call_count, 2)
        self.assertEqual(handler._send.call_args.args[0], 500)
        self.assertIn("response write", "\n".join(captured.output))

    def test_log_error_reaches_the_log_while_access_log_stays_muted(self):
        handler = self._handler("/api/tokens")
        with self.assertLogs("tokenserver", level="WARNING") as captured:
            handler.log_error("code %d, message %s", 400, "Bad request")
        self.assertIn("Bad request", "\n".join(captured.output))

        with self.assertNoLogs("tokenserver"):
            handler.log_message("%s", "GET /api/tokens 200")


class UsageComputeHealthTests(unittest.TestCase):
    """OBS-08: a crashed recompute may freeze the figures (the last good
    ones keep being served) but never silently -- a log at the transition,
    throttled repetition, usageComputeOk on GET /, and the recovery
    logged."""

    def test_compute_crash_logs_throttled_and_flags_the_root_payload(self):
        with mock.patch.object(tokenserver, "_compute_failing_since", None), \
                mock.patch.object(tokenserver, "_last_compute_error_logged",
                                  None), \
                mock.patch.object(tokenserver, "_last_result", {"v": 1}), \
                mock.patch.object(tokenserver, "_last_computed", 0.0), \
                mock.patch.object(tokenserver, "_snapshot_refreshing", True), \
                mock.patch.object(tokenserver, "_compute",
                                  side_effect=RuntimeError("boom")):
            with self.assertLogs("tokenserver", level="ERROR") as captured:
                tokenserver._refresh_usage_totals(Path("/x"))
            self.assertIn("frozen figures", "\n".join(captured.output))
            # A persistent error is throttled -- no new line within the window.
            with self.assertNoLogs("tokenserver"):
                tokenserver._refresh_usage_totals(Path("/x"))
            self.assertIsNotNone(tokenserver._compute_failing_since)
            # The last good snapshot keeps being served -- that is the intent.
            self.assertEqual(tokenserver._last_result, {"v": 1})

            handler = tokenserver.Handler.__new__(tokenserver.Handler)
            handler.path = "/"
            handler._send = mock.Mock()
            handler.do_GET()
            payload = handler._send.call_args.args[1]
            self.assertFalse(payload["usageComputeOk"])
            self.assertIsInstance(payload["usageComputeFailingForS"], int)

    def test_recovery_logs_the_transition_and_clears_the_flag(self):
        with mock.patch.object(tokenserver, "_compute_failing_since",
                               time.monotonic() - 42.0), \
                mock.patch.object(tokenserver, "_last_compute_error_logged",
                                  time.monotonic()), \
                mock.patch.object(tokenserver, "_last_result", None), \
                mock.patch.object(tokenserver, "_last_computed", 0.0), \
                mock.patch.object(tokenserver, "_snapshot_refreshing", True), \
                mock.patch.object(tokenserver, "_compute",
                                  return_value={"v": 2}):
            with self.assertLogs("tokenserver", level="INFO") as captured:
                tokenserver._refresh_usage_totals(Path("/x"))
            self.assertIn("healthy again", "\n".join(captured.output))
            self.assertIsNone(tokenserver._compute_failing_since)
            self.assertEqual(tokenserver._last_result, {"v": 2})

            handler = tokenserver.Handler.__new__(tokenserver.Handler)
            handler.path = "/"
            handler._send = mock.Mock()
            handler.do_GET()
            payload = handler._send.call_args.args[1]
            self.assertTrue(payload["usageComputeOk"])
            self.assertIsNone(payload["usageComputeFailingForS"])

            # The recovery closes the episode: a NEW error within the old
            # throttle window must log at once, not be silenced.
            self.assertIsNone(tokenserver._last_compute_error_logged)
            with mock.patch.object(tokenserver, "_compute",
                                   side_effect=RuntimeError("ny episod")), \
                    self.assertLogs("tokenserver", level="ERROR"):
                tokenserver._refresh_usage_totals(Path("/x"))


class MaxTrackerLiveHookTests(unittest.TestCase):
    """get_snapshot()'s observe_quota wiring: session/week windows, the
    *Stale: false gate, and Codex's natively-carried window_minutes."""

    @staticmethod
    def _base():
        return {
            "v": 1, "dayTokens": 0, "dayTokensPerHour": 0,
            "daySessions": 0, "monthTokens": 0,
            "at": "2026-08-07T12:00:00+02:00",
        }

    def _snapshot(self, now_ts, claude=None, codex=None, store=None):
        with tempfile.TemporaryDirectory() as temp_dir, \
                mock.patch.object(
                    tokenserver, "_persist_quota_records_async"), \
                mock.patch.object(tokenserver, "_compute",
                                  return_value=self._base()), \
                mock.patch.object(tokenserver, "get_limits",
                                  return_value=claude or {}), \
                mock.patch.object(tokenserver, "_read_codex_limits",
                                  return_value=codex or {}):
            # Seed a completed first scan: since issue #62 a None result
            # is answered with a placeholder while the scan runs in the
            # background, and these tests are about the quota fields.
            tokenserver._last_result = tokenserver._compute(Path("/unused"))
            tokenserver._last_computed = time.monotonic()
            return tokenserver.get_snapshot(
                Path("/unused"), history=StubHistory(), now_ts=now_ts,
                quota_cache=QuotaCache(Path(temp_dir) / "quota.json",
                                       now=lambda: now_ts),
                max_tracker_store=store)

    def test_live_claude_session_observation_uses_the_300_minute_window(self):
        store = mock.Mock()
        now_ts = 1_800_000_000
        self._snapshot(now_ts, claude={
            "sessionPct": 21.0,
            "sessionResetAt": now_ts + 3600,
        }, store=store)

        store.observe_quota.assert_any_call("claude", 300, 21.0, now_ts)

    def test_live_claude_week_observation_uses_the_10080_minute_window(self):
        store = mock.Mock()
        now_ts = 1_800_000_000
        self._snapshot(now_ts, claude={
            "weekPct": 47.0,
            "weekResetAt": now_ts + 300 * 60,
            "weekObservedAt": now_ts,
            "weekIdentity": tokenserver._quota_identity(
                "claude", "general_weekly"),
        }, store=store)

        store.observe_quota.assert_any_call("claude", 10080, 47.0, now_ts)

    def test_stale_or_absent_claude_never_reaches_observe_quota(self):
        store = mock.Mock()
        # No live claude payload at all: _resolve_weekly_quota's "live"
        # stays False (no cache hit either), session_pct stays None.
        self._snapshot(1_800_000_000, claude={}, store=store)

        for call in store.observe_quota.call_args_list:
            self.assertNotEqual(call.args[0], "claude")

    def test_codex_observations_carry_their_real_window_minutes(self):
        store = mock.Mock()
        now_ts = 1_800_000_000
        self._snapshot(now_ts, codex={
            "codexSessionPct": 12.0,
            "codexSessionResetMin": 90,
            "codexSessionWindowMinutes": 300,
            "codexWeekPct": 35.0,
            "codexWeekResetAt": now_ts + 300 * 60,
            "codexWeekObservedAt": now_ts,
            "codexWeekIdentity": tokenserver._quota_identity(
                "codex", "general_weekly", "synthetic"),
            "codexWeekWindowMinutes": 10080,
        }, store=store)

        store.observe_quota.assert_any_call("codex", 300, 12.0, now_ts)
        store.observe_quota.assert_any_call("codex", 10080, 35.0, now_ts)

    def test_codex_observation_without_window_minutes_is_never_guessed(self):
        store = mock.Mock()
        self._snapshot(1_800_000_000, codex={
            "codexSessionPct": 12.0,
            "codexSessionResetMin": 90,
            # deliberately no codexSessionWindowMinutes: never fabricate one
        }, store=store)

        for call in store.observe_quota.call_args_list:
            self.assertNotEqual(call.args[0], "codex")

    def test_no_store_means_the_hook_is_a_total_no_op(self):
        result = self._snapshot(1_800_000_000, claude={
            "sessionPct": 21.0, "sessionResetAt": 1_800_003_600})
        self.assertEqual(result["claudeSessionPct"], 21.0)  # ran normally


class MaxTrackerVolumeHookTests(unittest.TestCase):
    """_compute()'s observe_volume wiring: only newly-parsed records."""

    def setUp(self):
        self.previous_cache = tokenserver._file_cache
        tokenserver._file_cache = {}

    def tearDown(self):
        tokenserver._file_cache = self.previous_cache

    @staticmethod
    def _line(message_id, tokens):
        return json.dumps({
            "timestamp": datetime.now().astimezone().isoformat(),
            "sessionId": "session-a",
            "requestId": f"request-{message_id}",
            "message": {"id": message_id, "usage": {"input_tokens": tokens}},
        }) + "\n"

    def test_newly_parsed_records_observe_volume_exactly_once(self):
        store = mock.Mock()
        with tempfile.TemporaryDirectory() as temp_dir:
            projects = Path(temp_dir)
            (projects / "session.jsonl").write_text(self._line("first", 5))

            tokenserver._compute(projects, store)
            tokenserver._compute(projects, store)  # unchanged: no new work

        today = datetime.now().astimezone().strftime("%Y-%m-%d")
        store.observe_volume.assert_called_once_with("claude", today, 5)

    def test_growth_only_observes_the_new_tail(self):
        store = mock.Mock()
        with tempfile.TemporaryDirectory() as temp_dir:
            projects = Path(temp_dir)
            path = projects / "session.jsonl"
            path.write_text(self._line("first", 5))
            tokenserver._compute(projects, store)
            with path.open("a") as output:
                output.write(self._line("second", 7))
            tokenserver._compute(projects, store)

        today = datetime.now().astimezone().strftime("%Y-%m-%d")
        self.assertEqual(store.observe_volume.call_args_list, [
            mock.call("claude", today, 5),
            mock.call("claude", today, 7),
        ])

    def test_no_store_skips_the_volume_hook_entirely(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            projects = Path(temp_dir)
            (projects / "session.jsonl").write_text(self._line("first", 5))
            result = tokenserver._compute(projects)  # max_tracker_store=None

        self.assertEqual(result["dayTokens"], 5)


class MaxTrackerSingleWriterTests(unittest.TestCase):
    """Finding C: _compute()'s live volume scan and MaxTrackerStore's own
    backfill_step() both incrementally read ~/.claude/projects/**/*.jsonl.
    Without a single-writer boundary between them, a current-month Claude
    file gets its tokens counted twice -- once via each channel's own,
    independently-tracked byte offset into the exact same file. Drives a
    REAL store through BOTH channels (unlike MaxTrackerVolumeHookTests
    above, which only checks _compute's own call arguments in isolation
    via a mock) to prove the actual end-to-end total is never doubled."""

    def setUp(self):
        self.previous_cache = tokenserver._file_cache
        tokenserver._file_cache = {}

    def tearDown(self):
        tokenserver._file_cache = self.previous_cache

    @staticmethod
    def _line(message_id, tokens):
        return json.dumps({
            "timestamp": datetime.now().astimezone().isoformat(),
            "sessionId": "session-a",
            "requestId": f"request-{message_id}",
            "message": {"id": message_id, "usage": {"input_tokens": tokens}},
        }) + "\n"

    def test_live_scan_and_backfill_together_count_a_growing_file_once(self):
        # _compute() marks the store dirty and a REAL background thread
        # saves it (see _mark_max_tracker_dirty) whenever it observes
        # volume -- irrelevant to what this test checks (pure in-memory
        # counting), and left unpatched it can still be mid-write when
        # the tempdir below gets torn down. Patched out exactly like
        # MaxTrackerDirtyWriterTests isolates that separate concern.
        with mock.patch.object(tokenserver, "_mark_max_tracker_dirty"), \
                tempfile.TemporaryDirectory() as temp_dir:
            claude_root = Path(temp_dir) / "claude"
            claude_root.mkdir()
            codex_root = Path(temp_dir) / "codex"
            codex_root.mkdir()
            store = MaxTrackerStore(
                Path(temp_dir) / "max-tracker.json", codex_root, claude_root)

            path = claude_root / "session.jsonl"
            # A freshly written file's mtime is "now" -- current month --
            # the live scanner's exclusive territory per the single-writer
            # rule; backfill_step must defer to it entirely.
            path.write_text(self._line("first", 100))

            tokenserver._compute(claude_root, max_tracker_store=store)
            while store.backfill_step():
                pass

            today = datetime.now().astimezone().strftime("%Y-%m-%d")
            self.assertEqual(
                store._state["claude"]["days"][today]["vol"], 100)
            # Confirmed via the mechanism, not just the total: backfill
            # never READ this inode's content, but it DID record a
            # stat-only watermark at the file's current size (the other
            # half of the single-writer rule -- see the class docstring's
            # "live coverage advances the backfill watermark" note; a
            # deferred file with no bookkeeping at all would re-read and
            # double-count everything live already covered the moment it
            # ages into a new month).
            ino = path.stat().st_ino
            size_after_first = path.stat().st_size
            self.assertEqual(store._backfill["claude"], {
                ino: {"offset": size_after_first, "size": size_after_first,
                     "done": True, "discarding": False}})

            # The writer appends more -- both channels get another tick.
            with path.open("a") as output:
                output.write(self._line("second", 50))

            tokenserver._compute(claude_root, max_tracker_store=store)
            while store.backfill_step():
                pass

            self.assertEqual(
                store._state["claude"]["days"][today]["vol"], 150)
            # The watermark advanced to match -- still deferred (mtime is
            # "now" either way), still never read.
            size_after_second = path.stat().st_size
            self.assertGreater(size_after_second, size_after_first)
            self.assertEqual(store._backfill["claude"], {
                ino: {"offset": size_after_second, "size": size_after_second,
                     "done": True, "discarding": False}})

    def test_a_dormant_file_from_last_month_is_backfills_exclusive_territory(self):
        # See the patch note in the previous test -- same isolation from
        # the real background save thread _mark_max_tracker_dirty starts.
        with mock.patch.object(tokenserver, "_mark_max_tracker_dirty"), \
                tempfile.TemporaryDirectory() as temp_dir:
            claude_root = Path(temp_dir) / "claude"
            claude_root.mkdir()
            codex_root = Path(temp_dir) / "codex"
            codex_root.mkdir()
            store = MaxTrackerStore(
                Path(temp_dir) / "max-tracker.json", codex_root, claude_root)

            path = claude_root / "session.jsonl"
            # Local noon, expressed in UTC: the store owns the record by
            # its LOCAL day, and a fixed "T10:00:00Z" is the previous
            # evening west of UTC-10 (issue #66).
            old_timestamp = (
                datetime.fromisoformat("2020-01-15T12:00:00").astimezone()
                .astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
            path.write_text(json.dumps({
                "timestamp": old_timestamp, "sessionId": "session-a",
                "requestId": "request-old",
                "message": {"id": "old", "usage": {"input_tokens": 300}},
            }) + "\n")
            aged = time.time() - 40 * 86400
            os.utime(path, (aged, aged))

            # The live scanner's own month filter excludes it outright
            # (mtime predates the current month) -- _compute contributes
            # nothing for this file, by its own pre-existing rule.
            tokenserver._compute(claude_root, max_tracker_store=store)
            while store.backfill_step():
                pass

            self.assertEqual(
                store._state["claude"]["days"]["2020-01-15"]["vol"], 300)
            # Backfill is the one that actually touched it.
            self.assertEqual(len(store._backfill["claude"]), 1)


class StartupSnapshotTests(unittest.TestCase):
    """Issue #62: a 211 s first history scan used to run UNDER the cache
    lock inside get_snapshot, so every /api/tokens request queued behind
    it and timed out, and a healthy service restart showed STALE on the
    glass. The first request must now answer at once with a placeholder
    that says what it is, the scan runs in the background, its result is
    swapped in atomically, and a crashing scan is retried on the normal
    cadence rather than per request."""

    def setUp(self):
        self.previous = (
            tokenserver._last_result, tokenserver._last_computed,
            tokenserver._snapshot_refreshing, tokenserver._last_result_at,
            tokenserver._compute_failing_since,
            tokenserver._last_compute_error_logged,
        )
        tokenserver._last_result = None
        tokenserver._last_computed = 0.0
        tokenserver._snapshot_refreshing = False
        tokenserver._last_result_at = None
        tokenserver._compute_failing_since = None
        tokenserver._last_compute_error_logged = None

    def tearDown(self):
        (tokenserver._last_result, tokenserver._last_computed,
         tokenserver._snapshot_refreshing, tokenserver._last_result_at,
         tokenserver._compute_failing_since,
         tokenserver._last_compute_error_logged) = self.previous

    def _snapshot(self, temp_dir, projects_dir=Path("/unused")):
        return tokenserver.get_snapshot(
            projects_dir, history=StubHistory(), now_ts=1_800_000_000,
            quota_cache=QuotaCache(Path(temp_dir) / "quota.json"))

    def _wait_until_not_refreshing(self):
        for _ in range(200):
            if not tokenserver._snapshot_refreshing:
                return
            time.sleep(0.01)
        self.fail("first scan never finished")

    def test_first_request_answers_at_once_with_a_marked_placeholder(self):
        started = threading.Event()
        release = threading.Event()
        computed = {"v": 1, "dayTokens": 4321, "dayTokensPerHour": 7,
                    "daySessions": 2, "monthTokens": 99999,
                    "claudeSourcePresent": True, "value": {"state": "ok"}}

        def slow_compute(_projects_dir, _store=None):
            started.set()
            release.wait(timeout=2)
            return computed

        with mock.patch.object(tokenserver, "_compute",
                               side_effect=slow_compute), \
                mock.patch.object(tokenserver, "get_limits",
                                  return_value={}), \
                mock.patch.object(tokenserver, "_read_codex_limits",
                                  return_value={}), \
                mock.patch.object(
                    tokenserver, "_persist_quota_records_async"), \
                tempfile.TemporaryDirectory() as temp_dir:
            before = time.perf_counter()
            first = self._snapshot(temp_dir)
            elapsed = time.perf_counter() - before
            self.assertTrue(started.wait(timeout=1))

            # Within the two-second acceptance bound, by a wide margin.
            self.assertLess(elapsed, 0.5)
            # The placeholder is a complete v2 payload the firmware parser
            # accepts: numeric counters, the quota fields, the additive
            # marker saying the counters are not measurements.
            self.assertEqual(first["v"], 2)
            for key in ("dayTokens", "dayTokensPerHour", "daySessions",
                        "monthTokens"):
                self.assertEqual(first[key], 0)
            self.assertFalse(first["claudeSourcePresent"])
            self.assertEqual(first["usageTotals"]["state"], "refreshing")
            self.assertTrue(first["usageTotals"]["placeholder"])
            self.assertIsInstance(first["usageTotals"]["sinceS"], int)
            self.assertIn("claudeWeekStale", first)
            self.assertEqual(first["value"]["state"], "no_plan_cost")
            self.assertTrue(tokenserver._snapshot_refreshing)

            # A second request while the scan runs does NOT start another.
            second = self._snapshot(temp_dir)
            self.assertEqual(second["usageTotals"]["state"], "refreshing")
            self.assertEqual(tokenserver._compute.call_count, 1)

            release.set()
            self._wait_until_not_refreshing()
            third = self._snapshot(temp_dir)
            self.assertEqual(third["dayTokens"], 4321)
            self.assertEqual(third["usageTotals"]["state"], "ready")
            self.assertFalse(third["usageTotals"]["placeholder"])
            self.assertIsInstance(third["usageTotals"]["ageS"], int)
            self.assertEqual(tokenserver._compute.call_count, 1)

    def test_the_totals_block_describes_the_counters_it_rides_on(self):
        """Codex review of #104: the block used to be computed AFTER the
        lock was released, so a first scan landing in between labelled
        placeholder zeros `ready` and the publisher would have relayed
        them. Simulate exactly that: the scan completes while the quota
        part of the payload is being built."""
        computed = {"v": 1, "dayTokens": 4321, "dayTokensPerHour": 7,
                    "daySessions": 2, "monthTokens": 99999,
                    "claudeSourcePresent": True, "value": {"state": "ok"}}

        def scan_lands_now():
            with tokenserver._cache_lock:
                tokenserver._last_result = computed
                tokenserver._last_result_at = time.monotonic()
                tokenserver._snapshot_refreshing = False
            return {}

        with mock.patch.object(tokenserver, "_start_usage_refresh"), \
                mock.patch.object(tokenserver, "get_limits",
                                  side_effect=scan_lands_now), \
                mock.patch.object(tokenserver, "_read_codex_limits",
                                  return_value={}), \
                mock.patch.object(
                    tokenserver, "_persist_quota_records_async"), \
                tempfile.TemporaryDirectory() as temp_dir:
            snapshot = self._snapshot(temp_dir)
        self.assertEqual(snapshot["dayTokens"], 0)
        self.assertTrue(snapshot["usageTotals"]["placeholder"])
        self.assertEqual(snapshot["usageTotals"]["state"], "refreshing")
        self.assertTrue(tokenserver.usage_totals_are_placeholders(snapshot))

    def test_placeholders_go_only_to_clients_that_declared_they_understand(self):
        """An already-flashed panel applies whatever parses; it never sent
        the header, so it gets the contract's error form and keeps its last
        good values (honestly STALE later) instead of learning zeros."""
        placeholder = {"v": 2, "dayTokens": 0,
                       "usageTotals": {"state": "refreshing", "sinceS": 3,
                                       "placeholder": True}}
        measured = {"v": 2, "dayTokens": 4321,
                    "usageTotals": {"state": "ready", "ageS": 2,
                                    "placeholder": False}}
        for accepts, payload, expected_code in (
                (None, placeholder, 503),
                ("usage-totals", placeholder, 200),
                ("agent-rows, USAGE-TOTALS", placeholder, 200),
                ("something-else", placeholder, 503),
                (None, measured, 200)):
            with self.subTest(accepts=accepts, code=expected_code):
                handler = tokenserver.Handler.__new__(tokenserver.Handler)
                handler.path = "/api/tokens"
                handler.headers = {}
                if accepts is not None:
                    handler.headers = {"X-VibePulse-Accepts": accepts}
                handler.projects_dir = Path("/unused")
                handler.max_tracker_store = None
                handler._send = mock.Mock()
                handler._record_panel_poll = mock.Mock()
                with mock.patch.object(tokenserver, "get_snapshot",
                                       return_value=dict(payload)):
                    handler.do_GET()
                code, body = handler._send.call_args.args
                self.assertEqual(code, expected_code)
                if expected_code == 503:
                    self.assertIn("error", body)
                    self.assertEqual(body["usageTotals"],
                                     payload["usageTotals"])
                    self.assertNotIn("dayTokens", body)
                else:
                    self.assertNotIn("error", body)
                    self.assertEqual(body["dayTokens"], payload["dayTokens"])

    def test_a_crashing_first_scan_is_retried_on_the_cadence_not_per_request(self):
        with mock.patch.object(tokenserver, "_compute",
                               side_effect=RuntimeError("boom")), \
                mock.patch.object(tokenserver, "get_limits",
                                  return_value={}), \
                mock.patch.object(tokenserver, "_read_codex_limits",
                                  return_value={}), \
                mock.patch.object(
                    tokenserver, "_persist_quota_records_async"), \
                tempfile.TemporaryDirectory() as temp_dir:
            with self.assertLogs("tokenserver", level="ERROR"):
                first = self._snapshot(temp_dir)
                self._wait_until_not_refreshing()
            # The scan thread may already have crashed while the first
            # payload was being built; either name is honest, and both
            # say placeholder.
            self.assertIn(first["usageTotals"]["state"],
                          ("refreshing", "failing"))
            self.assertTrue(first["usageTotals"]["placeholder"])
            self.assertEqual(tokenserver._compute.call_count, 1)
            self.assertIsNone(tokenserver._last_result)

            # Straight after the crash: still a placeholder, no new thread,
            # and the state says FAILING, not "still running" (a crashed
            # scan is not a warm-up).
            second = self._snapshot(temp_dir)
            self.assertEqual(second["usageTotals"]["state"], "failing")
            self.assertTrue(second["usageTotals"]["placeholder"])
            self.assertIsInstance(second["usageTotals"]["sinceS"], int)
            self.assertEqual(tokenserver._compute.call_count, 1)

            # Once the normal recompute cadence has passed, one retry (its
            # error line is throttled by OBS-08's window, so no assertLogs).
            tokenserver._last_computed -= tokenserver.RECOMPUTE_EVERY_S + 1
            self._snapshot(temp_dir)
            self._wait_until_not_refreshing()
            self.assertEqual(tokenserver._compute.call_count, 2)

    def test_root_payload_names_the_three_usage_total_states(self):
        handler = tokenserver.Handler.__new__(tokenserver.Handler)
        handler.path = "/"
        handler._send = mock.Mock()

        handler.do_GET()
        payload = handler._send.call_args.args[1]
        self.assertEqual(payload["usageTotals"]["state"], "refreshing")
        self.assertTrue(payload["usageTotals"]["placeholder"])
        self.assertIsInstance(payload["usageTotals"]["sinceS"], int)
        self.assertTrue(payload["usageComputeOk"])

        # Crashing before any scan completed: failing, still a placeholder.
        tokenserver._compute_failing_since = time.monotonic() - 5
        handler.do_GET()
        payload = handler._send.call_args.args[1]
        self.assertEqual(payload["usageTotals"]["state"], "failing")
        self.assertTrue(payload["usageTotals"]["placeholder"])
        self.assertFalse(payload["usageComputeOk"])
        tokenserver._compute_failing_since = None

        tokenserver._last_result = {"v": 1}
        tokenserver._last_result_at = time.monotonic() - 12
        handler.do_GET()
        payload = handler._send.call_args.args[1]
        self.assertEqual(payload["usageTotals"]["state"], "ready")
        self.assertFalse(payload["usageTotals"]["placeholder"])
        self.assertGreaterEqual(payload["usageTotals"]["ageS"], 12)

        tokenserver._compute_failing_since = time.monotonic() - 5
        handler.do_GET()
        payload = handler._send.call_args.args[1]
        self.assertEqual(payload["usageTotals"]["state"], "failing")
        self.assertFalse(payload["usageTotals"]["placeholder"])
        self.assertFalse(payload["usageComputeOk"])

    def test_placeholder_satisfies_the_smoke_shape_and_the_device_budget(self):
        from tools.tokenserver import smoke
        with mock.patch.object(tokenserver, "_compute",
                               side_effect=RuntimeError("never")), \
                mock.patch.object(tokenserver, "get_limits",
                                  return_value={}), \
                mock.patch.object(tokenserver, "_read_codex_limits",
                                  return_value={}), \
                mock.patch.object(
                    tokenserver, "_persist_quota_records_async"), \
                tempfile.TemporaryDirectory() as temp_dir:
            with self.assertLogs("tokenserver", level="ERROR"):
                snapshot = self._snapshot(temp_dir)
                self._wait_until_not_refreshing()
        expected_v, required, shape = smoke.ENDPOINT_SHAPE["/api/tokens"]
        self.assertEqual(snapshot["v"], expected_v)
        self.assertTrue(set(required) <= set(snapshot))
        self.assertIsNone(shape(snapshot))
        self.assertNotIn("error", snapshot)
class MaxTrackerBackfillLoopTests(unittest.TestCase):
    def test_the_first_backfill_failure_logs_even_on_a_freshly_booted_host(self):
        # Codex review of #103: a 0.0 sentinel minus a young monotonic clock
        # sat inside the throttle window and swallowed the first failure.
        stop = threading.Event()
        store = mock.Mock()
        calls = []

        def failing_step():
            calls.append(1)
            if len(calls) >= 3:
                stop.set()
            raise RuntimeError("trasig sessionsfil")

        store.backfill_step.side_effect = failing_step
        with mock.patch.object(tokenserver.time, "monotonic",
                               return_value=42.0), \
                mock.patch.object(tokenserver, "MAX_TRACKER_BACKFILL_TICK_S",
                                  0.0), \
                self.assertLogs("tokenserver", level="WARNING") as captured:
            tokenserver._run_max_tracker_backfill(store, stop)
        lines = [line for line in captured.output
                 if "backfill step failed" in line]
        # Logged once, immediately; the two retries inside the window are
        # throttled.
        self.assertEqual(len(lines), 1)
        self.assertIn("RuntimeError: trasig sessionsfil", lines[0])
        self.assertEqual(len(calls), 3)


class MaxTrackerDirtyWriterTests(unittest.TestCase):
    def setUp(self):
        self.previous = (
            tokenserver._max_tracker_dirty,
            tokenserver._max_tracker_writer_running,
            tokenserver._last_save_error_logged,
            tokenserver._max_tracker_save_failing_since,
        )
        tokenserver._max_tracker_dirty = False
        tokenserver._max_tracker_writer_running = False
        # None = "never logged" -- 0.0 would have swallowed the first error
        # on a machine with short uptime, since monotonic counts from boot
        # (CI tripped exactly that).
        tokenserver._last_save_error_logged = None
        tokenserver._max_tracker_save_failing_since = None

    def tearDown(self):
        (tokenserver._max_tracker_dirty,
         tokenserver._max_tracker_writer_running,
         tokenserver._last_save_error_logged,
         tokenserver._max_tracker_save_failing_since) = self.previous

    def test_a_failing_save_is_visible_on_the_root_payload_until_it_recovers(self):
        # Issue #62: ENOSPC on the state file is degraded health, not a
        # log line nobody reads. GET / carries the episode.
        store = mock.Mock()
        store.save.side_effect = OSError(28, "No space left on device")
        handler = tokenserver.Handler.__new__(tokenserver.Handler)
        handler.path = "/"
        handler._send = mock.Mock()

        with self.assertLogs("tokenserver", level="ERROR"):
            tokenserver._mark_max_tracker_dirty(store)
            for _ in range(50):
                if store.save.called:
                    break
                time.sleep(0.01)
            self._wait_for_writer_stop()
        handler.do_GET()
        payload = handler._send.call_args.args[1]
        self.assertFalse(payload["maxTrackerSaveOk"])
        self.assertIsInstance(payload["maxTrackerSaveFailingForS"], int)

        store.save.side_effect = None
        with self.assertLogs("tokenserver", level="INFO"):
            tokenserver._mark_max_tracker_dirty(store)
            for _ in range(50):
                if store.save.call_count == 2:
                    break
                time.sleep(0.01)
            self._wait_for_writer_stop()
        handler.do_GET()
        payload = handler._send.call_args.args[1]
        self.assertTrue(payload["maxTrackerSaveOk"])
        self.assertIsNone(payload["maxTrackerSaveFailingForS"])

    def _wait_for_writer_stop(self):
        for _ in range(50):
            if not tokenserver._max_tracker_writer_running:
                return
            time.sleep(0.01)
        self.fail("the writer thread never stopped")

    def test_marking_dirty_eventually_saves_off_the_calling_thread(self):
        store = mock.Mock()
        calling_thread = threading.current_thread()
        saved_from = []
        store.save.side_effect = (
            lambda: saved_from.append(threading.current_thread()))

        tokenserver._mark_max_tracker_dirty(store)

        for _ in range(50):
            if store.save.called:
                break
            time.sleep(0.01)

        store.save.assert_called_once()
        self.assertNotEqual(saved_from[0], calling_thread)

    def test_bursts_of_dirty_marks_coalesce_without_a_second_writer(self):
        store = mock.Mock()
        entered = threading.Event()
        release = threading.Event()

        def slow_save():
            entered.set()
            release.wait(timeout=1)

        store.save.side_effect = slow_save

        tokenserver._mark_max_tracker_dirty(store)
        self.assertTrue(entered.wait(timeout=1))
        for _ in range(5):  # burst while the writer is mid-save
            tokenserver._mark_max_tracker_dirty(store)
        release.set()

        for _ in range(50):
            if not tokenserver._max_tracker_writer_running:
                break
            time.sleep(0.01)

        # Coalesced into (at most) one trailing save after the in-flight
        # one, never a save per dirty mark.
        self.assertLessEqual(store.save.call_count, 2)

    def test_failed_save_keeps_dirty_so_the_next_mark_retries(self):
        # Was: dirty was cleared BEFORE save() and the error swallowed -- a
        # disk or permission failure threw the observations away silently
        # until some unrelated event happened to mark again (OBS-10 in the
        # observability backlog).
        store = mock.Mock()
        store.save.side_effect = OSError("disk full")

        with self.assertLogs("tokenserver", level="ERROR") as captured:
            tokenserver._mark_max_tracker_dirty(store)
            for _ in range(50):
                if store.save.called:
                    break
                time.sleep(0.01)
            self._wait_for_writer_stop()

        store.save.assert_called_once()
        self.assertTrue(tokenserver._max_tracker_dirty)
        self.assertIn("save failed", "\n".join(captured.output))

        # The next mark tries again -- the signal survived the error, and
        # the successful write closes the episode in the log.
        store.save.side_effect = None
        with self.assertLogs("tokenserver", level="INFO") as recovered:
            tokenserver._mark_max_tracker_dirty(store)
            for _ in range(50):
                if store.save.call_count == 2:
                    break
                time.sleep(0.01)
            self._wait_for_writer_stop()
        self.assertEqual(store.save.call_count, 2)
        self.assertFalse(tokenserver._max_tracker_dirty)
        self.assertIn("succeeded again", "\n".join(recovered.output))
        # The episode is closed: a new error logs at once although the old
        # throttle window has not expired yet.
        store.save.side_effect = OSError("disk full again")
        with self.assertLogs("tokenserver", level="ERROR"):
            tokenserver._mark_max_tracker_dirty(store)
            for _ in range(50):
                if store.save.call_count == 3:
                    break
                time.sleep(0.01)
            self._wait_for_writer_stop()
        self.assertTrue(tokenserver._max_tracker_dirty)


class MaxTrackerBackfillFailureLogTests(unittest.TestCase):
    def test_loop_ticks_forever_and_marks_dirty_only_on_progress(self):
        store = mock.Mock()
        store.backfill_step.return_value = True
        stop_event = threading.Event()

        with mock.patch.object(
                tokenserver, "MAX_TRACKER_BACKFILL_TICK_S", 0.01), \
                mock.patch.object(
                    tokenserver, "_mark_max_tracker_dirty") as dirty:
            thread = threading.Thread(
                target=tokenserver._run_max_tracker_backfill,
                args=(store, stop_event))
            thread.start()
            for _ in range(200):
                if store.backfill_step.call_count >= 3:
                    break
                time.sleep(0.005)
            stop_event.set()
            thread.join(timeout=1)

        self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(store.backfill_step.call_count, 3)
        self.assertGreaterEqual(dirty.call_count, 3)

    def test_loop_keeps_polling_after_backfill_step_goes_idle(self):
        store = mock.Mock()
        store.backfill_step.return_value = False
        stop_event = threading.Event()

        with mock.patch.object(
                tokenserver, "MAX_TRACKER_BACKFILL_TICK_S", 0.01), \
                mock.patch.object(
                    tokenserver, "_mark_max_tracker_dirty") as dirty:
            thread = threading.Thread(
                target=tokenserver._run_max_tracker_backfill,
                args=(store, stop_event))
            thread.start()
            for _ in range(200):
                if store.backfill_step.call_count >= 3:
                    break
                time.sleep(0.005)
            stop_event.set()
            thread.join(timeout=1)

        self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(store.backfill_step.call_count, 3)
        dirty.assert_not_called()  # idle: cheap glob+stat only, never saved


class MaxTrackerEndpointTests(unittest.TestCase):
    @staticmethod
    def _stub_payload():
        return {
            "v": 1, "weeks": 20, "stale": False, "codingStreakDays": None,
            "claude": {"avgPeakPct": None, "maxWeeksStreak": 0,
                       "maxWeeks": 0, "maxDays": 0, "weekMaxed": [0] * 20,
                       "days": [[-1, -1]] * 140},
            "codex": {"avgPeakPct": None, "maxWeeksStreak": 0,
                      "maxWeeks": 0, "maxDays": 0, "weekMaxed": [0] * 20,
                      "days": [[-1, -1]] * 140},
        }

    def _handler(self, max_tracker_store, plans=None):
        handler = tokenserver.Handler.__new__(tokenserver.Handler)
        handler.path = "/api/max-tracker"
        handler.projects_dir = Path("/private/source/path")
        handler.agent_status = mock.Mock()
        handler.max_tracker_store = max_tracker_store
        handler.plans = plans or {"claude": "max20x", "codex": "plus"}
        handler._send = mock.Mock()
        return handler

    def test_route_serves_v1_payload_with_stale_mirroring_quota_cache(self):
        store = mock.Mock()
        store.snapshot.return_value = self._stub_payload()
        handler = self._handler(store)
        with mock.patch.object(
                tokenserver, "get_snapshot",
                return_value={"claudeWeekStale": True,
                             "codexWeekStale": False}):
            handler.do_GET()

        handler._send.assert_called_once()
        code, payload = handler._send.call_args.args
        self.assertEqual(code, 200)
        self.assertEqual(payload["v"], 1)
        self.assertEqual(payload["weeks"], 20)
        self.assertIn("claude", payload)
        self.assertIn("codex", payload)
        self.assertTrue(payload["stale"])

        store.snapshot.assert_called_once()
        call_args = store.snapshot.call_args.args
        self.assertEqual(call_args[1], {"claude": "max20x", "codex": "plus"})

    def test_route_is_not_stale_when_both_quota_windows_are_live(self):
        store = mock.Mock()
        store.snapshot.return_value = self._stub_payload()
        handler = self._handler(store)
        with mock.patch.object(
                tokenserver, "get_snapshot",
                return_value={"claudeWeekStale": False,
                             "codexWeekStale": False}):
            handler.do_GET()

        payload = handler._send.call_args.args[1]
        self.assertFalse(payload["stale"])

    def test_route_is_stale_when_only_codex_week_is_stale(self):
        store = mock.Mock()
        store.snapshot.return_value = self._stub_payload()
        handler = self._handler(store)
        with mock.patch.object(
                tokenserver, "get_snapshot",
                return_value={"claudeWeekStale": False,
                             "codexWeekStale": True}):
            handler.do_GET()

        payload = handler._send.call_args.args[1]
        self.assertTrue(payload["stale"])

    def test_route_error_is_sanitized(self):
        handler = self._handler(mock.Mock())
        with mock.patch.object(
                tokenserver, "get_snapshot",
                side_effect=RuntimeError("/private/source/path secret")), \
                self.assertLogs("tokenserver", level="ERROR"):
            handler.do_GET()

        handler._send.assert_called_once_with(
            500, {"error": "internal server error"})

    def test_root_listing_includes_max_tracker(self):
        handler = tokenserver.Handler.__new__(tokenserver.Handler)
        handler.path = "/"
        handler.agent_status = mock.Mock()
        handler._send = mock.Mock()

        handler.do_GET()

        payload = handler._send.call_args.args[1]
        self.assertIn("/api/max-tracker", payload["endpoints"])


class ArgumentParsingTests(unittest.TestCase):
    def test_claude_plan_choices_reject_unknown_value(self):
        parser = tokenserver._build_arg_parser()
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["--claude-plan", "not-a-real-plan"])

    def test_codex_plan_choices_reject_unknown_value(self):
        parser = tokenserver._build_arg_parser()
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["--codex-plan", "not-a-real-plan"])

    def test_valid_plan_flags_are_accepted(self):
        parser = tokenserver._build_arg_parser()
        args = parser.parse_args(
            ["--claude-plan", "max5x", "--codex-plan", "pro"])
        self.assertEqual(args.claude_plan, "max5x")
        self.assertEqual(args.codex_plan, "pro")

    def test_plan_flags_default_to_none(self):
        parser = tokenserver._build_arg_parser()
        args = parser.parse_args([])
        self.assertIsNone(args.claude_plan)
        self.assertIsNone(args.codex_plan)

    def test_interaction_switches_are_independent_and_default_off(self):
        parser = tokenserver._build_arg_parser()
        defaults = parser.parse_args([])
        self.assertFalse(defaults.interactions)
        self.assertIsNone(defaults.claude_interactions)
        self.assertIsNone(defaults.codex_interactions)
        self.assertIsNone(defaults.interaction_detail)
        self.assertIsNone(defaults.legacy_claude_panel_v1)
        self.assertIsNone(defaults.interaction_relay)
        self.assertIsNone(defaults.agent_status_relay)

        claude = parser.parse_args(["--claude-interactions"])
        codex = parser.parse_args(["--codex-interactions"])
        legacy = parser.parse_args(["--interactions"])
        legacy_panel = parser.parse_args(["--legacy-claude-panel-v1"])
        modern_panel = parser.parse_args(["--no-legacy-claude-panel-v1"])
        relay = parser.parse_args([
            "--interaction-relay", "https://relay.example"])
        relay_off = parser.parse_args(["--no-interaction-relay"])
        status_relay = parser.parse_args(["--agent-status-relay"])
        status_relay_off = parser.parse_args(["--no-agent-status-relay"])
        self.assertTrue(claude.claude_interactions)
        self.assertFalse(claude.codex_interactions)
        self.assertTrue(codex.codex_interactions)
        self.assertFalse(codex.claude_interactions)
        self.assertTrue(legacy.interactions)
        self.assertIsNone(legacy.codex_interactions)
        self.assertTrue(legacy_panel.legacy_claude_panel_v1)
        self.assertFalse(modern_panel.legacy_claude_panel_v1)
        self.assertEqual(relay.interaction_relay, "https://relay.example")
        self.assertIs(relay_off.interaction_relay, False)
        self.assertTrue(status_relay.agent_status_relay)
        self.assertFalse(status_relay_off.agent_status_relay)

    def test_saved_true_switches_can_be_disabled_and_persisted(self):
        parser = tokenserver._build_arg_parser()
        all_on = VibePulseConfig(
            claude_interactions=True,
            codex_interactions=True,
            interaction_detail=True,
            legacy_claude_panel_v1=True,
            interaction_relay=True,
            agent_status_relay=True,
            interaction_relay_url="https://relay.example",
            interaction_mailbox="vp_A1b2C3d4E5f6G7h8",
        )
        with tempfile.TemporaryDirectory(prefix="interaction-optout-") as tmp:
            path = Path(tmp) / "config.json"
            save_config(path, all_on)

            codex_off = tokenserver._resolve_interaction_config(
                parser.parse_args(["--no-codex-interactions"]), path=path)
            self.assertEqual(codex_off, VibePulseConfig(
                claude_interactions=True,
                codex_interactions=False,
                interaction_detail=True,
                legacy_claude_panel_v1=True,
                interaction_relay=True,
                agent_status_relay=True,
                interaction_relay_url="https://relay.example",
                interaction_mailbox="vp_A1b2C3d4E5f6G7h8",
            ))
            self.assertEqual(load_config(path), codex_off)

            save_config(path, all_on)
            all_off = tokenserver._resolve_interaction_config(
                parser.parse_args([
                    "--no-claude-interactions",
                    "--no-codex-interactions",
                    "--no-interaction-detail",
                    "--no-legacy-claude-panel-v1",
                    "--no-interaction-relay",
                    "--no-agent-status-relay",
                ]), path=path)
            self.assertEqual(all_off, VibePulseConfig(
                interaction_relay_url="https://relay.example",
                interaction_mailbox="vp_A1b2C3d4E5f6G7h8"))
            self.assertEqual(load_config(path), all_off)

    @unittest.skipUnless(os.name == "posix", "forked lock regression")
    def test_concurrent_independent_enables_merge_without_lost_update(self):
        parser = tokenserver._build_arg_parser()
        context = multiprocessing.get_context("fork")
        first_loaded = context.Event()
        second_loaded = context.Event()
        second_saved = context.Event()

        with tempfile.TemporaryDirectory(prefix="interaction-merge-") as tmp:
            path = Path(tmp) / "config.json"

            def resolve(role, cli):
                real_load = load_config
                real_save = save_config
                saw_concurrent_load = False

                def synchronized_load(config_path):
                    nonlocal saw_concurrent_load
                    loaded = real_load(config_path)
                    if role == "claude":
                        first_loaded.set()
                        saw_concurrent_load = second_loaded.wait(1.0)
                    else:
                        second_loaded.set()
                    return loaded

                def ordered_save(config_path, config):
                    if role == "claude" and saw_concurrent_load:
                        if not second_saved.wait(2.0):
                            raise RuntimeError("second config save did not finish")
                    real_save(config_path, config)
                    if role == "codex":
                        second_saved.set()

                with mock.patch.object(
                        tokenserver, "load_config",
                        side_effect=synchronized_load), mock.patch.object(
                            tokenserver, "save_config",
                            side_effect=ordered_save):
                    tokenserver._resolve_interaction_config(
                        parser.parse_args([cli]), path=path)

            claude = context.Process(
                target=resolve, args=("claude", "--claude-interactions"))
            codex = context.Process(
                target=resolve, args=("codex", "--codex-interactions"))

            def stop_children():
                for child in (claude, codex):
                    if child.is_alive():
                        child.terminate()
                    if child.pid is not None:
                        child.join()

            self.addCleanup(stop_children)
            claude.start()
            self.assertTrue(first_loaded.wait(2.0))
            codex.start()
            claude.join(5.0)
            codex.join(5.0)
            stop_children()

            self.assertEqual(claude.exitcode, 0)
            self.assertEqual(codex.exitcode, 0)
            self.assertEqual(load_config(path), VibePulseConfig(
                claude_interactions=True,
                codex_interactions=True,
            ))

    def test_legacy_alias_conflicts_clearly_with_explicit_claude_opt_out(self):
        parser = tokenserver._build_arg_parser()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            parser.parse_args([
                "--interactions", "--no-claude-interactions"])
        self.assertIn("not allowed with argument", stderr.getvalue())

    def test_interaction_help_explains_saved_state_and_opt_outs(self):
        help_text = tokenserver._build_arg_parser().format_help()

        for flag in (
                "--no-claude-interactions", "--no-codex-interactions",
                "--no-interaction-detail", "--legacy-claude-panel-v1",
                "--no-legacy-claude-panel-v1", "--interaction-relay",
                "--no-interaction-relay", "--agent-status-relay",
                "--no-agent-status-relay"):
            self.assertIn(flag, help_text)
        self.assertIn("saved", help_text.lower())
        self.assertIn("disable", help_text.lower())

    def test_handler_provider_defaults_are_strictly_off(self):
        self.assertIs(tokenserver.Handler.claude_interactions, False)
        self.assertIs(tokenserver.Handler.codex_interactions, False)
        self.assertIs(tokenserver.Handler.legacy_claude_panel_v1, False)
        self.assertEqual(tokenserver.Handler.interaction_relay_status, "off")

    def test_relay_cli_enable_and_disable_merge_without_touching_providers(self):
        parser = tokenserver._build_arg_parser()
        with tempfile.TemporaryDirectory(prefix="interaction-relay-") as tmp:
            path = Path(tmp) / "config.json"
            original = VibePulseConfig(
                claude_interactions=True,
                interaction_detail=True,
                interaction_mailbox="vp_A1b2C3d4E5f6G7h8")
            save_config(path, original)

            enabled = tokenserver._resolve_interaction_config(
                parser.parse_args([
                    "--interaction-relay", "https://relay.example"]),
                path=path)
            self.assertEqual(enabled, VibePulseConfig(
                claude_interactions=True,
                interaction_detail=True,
                interaction_relay=True,
                interaction_relay_url="https://relay.example",
                interaction_mailbox="vp_A1b2C3d4E5f6G7h8"))

            disabled = tokenserver._resolve_interaction_config(
                parser.parse_args(["--no-interaction-relay"]), path=path)
            self.assertFalse(disabled.interaction_relay)
            self.assertTrue(disabled.claude_interactions)
            self.assertTrue(disabled.interaction_detail)
            self.assertEqual(
                disabled.interaction_relay_url, "https://relay.example")
            self.assertEqual(
                disabled.interaction_mailbox, "vp_A1b2C3d4E5f6G7h8")

    def test_legacy_claude_panel_v1_choice_persists_without_changing_others(self):
        parser = tokenserver._build_arg_parser()
        with tempfile.TemporaryDirectory(prefix="interaction-config-") as tmp:
            path = Path(tmp) / "config.json"
            original = VibePulseConfig(
                claude_interactions=True, codex_interactions=True,
                interaction_detail=True)
            save_config(path, original)

            enabled = tokenserver._resolve_interaction_config(
                parser.parse_args(["--legacy-claude-panel-v1"]), path=path)
            self.assertEqual(enabled, VibePulseConfig(
                claude_interactions=True, codex_interactions=True,
                interaction_detail=True, legacy_claude_panel_v1=True))
            self.assertEqual(load_config(path), enabled)

            disabled = tokenserver._resolve_interaction_config(
                parser.parse_args(["--no-legacy-claude-panel-v1"]),
                path=path)
            self.assertEqual(disabled, original)
            self.assertEqual(load_config(path), original)

    def test_saved_choices_persist_and_legacy_alias_enables_only_claude(self):
        parser = tokenserver._build_arg_parser()
        with tempfile.TemporaryDirectory(prefix="interaction-config-") as tmp:
            path = Path(tmp) / "config.json"
            codex = tokenserver._resolve_interaction_config(
                parser.parse_args([
                    "--codex-interactions", "--interaction-detail"]),
                path=path)
            self.assertEqual(codex, VibePulseConfig(
                codex_interactions=True, interaction_detail=True))
            self.assertEqual(load_config(path), codex)

            persisted = tokenserver._resolve_interaction_config(
                parser.parse_args([]), path=path)
            self.assertEqual(persisted, codex)

            path.unlink()
            legacy = tokenserver._resolve_interaction_config(
                parser.parse_args(["--interactions"]), path=path)
            self.assertEqual(legacy, VibePulseConfig(
                claude_interactions=True))
            self.assertFalse(legacy.codex_interactions)

    def test_explicit_cli_survives_invalid_saved_config_fail_closed(self):
        parser = tokenserver._build_arg_parser()
        with tempfile.TemporaryDirectory(prefix="interaction-config-") as tmp:
            path = Path(tmp) / "config.json"
            path.write_text('{"codex_interactions":"yes"}',
                            encoding="utf-8")

            with self.assertLogs("tokenserver", level="ERROR"):
                resolved = tokenserver._resolve_interaction_config(
                    parser.parse_args(["--claude-interactions"]), path=path)

            self.assertEqual(resolved, VibePulseConfig(
                claude_interactions=True))
            self.assertEqual(load_config(path), resolved)

    def test_store_exists_if_and_only_if_a_provider_is_enabled(self):
        handler = tokenserver.Handler
        saved = (
            handler.interaction_store,
            handler.interaction_timeout_s,
            handler.claude_interactions,
            handler.codex_interactions,
            handler.interaction_detail,
            getattr(handler, "legacy_claude_panel_v1", False),
        )

        def restore():
            (handler.interaction_store, handler.interaction_timeout_s,
             handler.claude_interactions, handler.codex_interactions,
             handler.interaction_detail,
             handler.legacy_claude_panel_v1) = saved

        self.addCleanup(restore)
        cases = (
            (VibePulseConfig(), False),
            (VibePulseConfig(interaction_detail=True), False),
            (VibePulseConfig(claude_interactions=True), True),
            (VibePulseConfig(codex_interactions=True), True),
            (VibePulseConfig(claude_interactions=True,
                             codex_interactions=True), True),
        )
        with mock.patch.object(
                tokenserver.interactions, "read_device_key",
                return_value="a" * 64):
            for config, expected_store in cases:
                with self.subTest(config=config):
                    tokenserver._configure_interactions(
                        config, interaction_timeout=30.0)
                    self.assertEqual(handler.interaction_store is not None,
                                     expected_store)
                    self.assertEqual(handler.claude_interactions,
                                     config.claude_interactions)
                    self.assertEqual(handler.codex_interactions,
                                     config.codex_interactions)
                    self.assertEqual(handler.interaction_detail,
                                     config.interaction_detail)
                    self.assertEqual(
                        handler.legacy_claude_panel_v1,
                        config.legacy_claude_panel_v1)


class RepositoryRunnerTests(unittest.TestCase):
    def test_default_runner_includes_config_and_codex_route_suites_once(self):
        # The module list lives in test/tokenserver-suite.txt (one line per
        # module), shared by test/run.sh and CI so the two can never drift.
        root = Path(__file__).resolve().parents[2]
        suite = (root / "test" / "tokenserver-suite.txt").read_text(
            encoding="utf-8")
        modules = [line.strip() for line in suite.splitlines()
                   if line.strip() and not line.startswith("#")]

        for module in ("tools.tokenserver.test_vibepulse_config",
                       "tools.tokenserver.test_codex_interactions",
                       "tools.tokenserver.test_interaction_relay",
                       "tools.tokenserver.test_interaction_relay_integration"):
            self.assertEqual(modules.count(module), 1, module)

        runner = (root / "test" / "run.sh").read_text(encoding="utf-8")
        self.assertIn("test/tokenserver-suite.txt", runner)


class InteractionRelayConfigTests(unittest.TestCase):
    MAILBOX = "vp_A1b2C3d4E5f6G7h8"
    TOKEN = "ERERERERERERERERERERERERERERERERERERERERERE"
    SECRET = "a" * 64

    class FakeRelay:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.started = False
            self.stopped = False

        def start(self):
            self.started = True

        def stop(self):
            self.stopped = True

    def setUp(self):
        self.test_home = tempfile.TemporaryDirectory(
            prefix="vibepulse-relay-config-test-")
        self.addCleanup(self.test_home.cleanup)
        home_patch = mock.patch.object(
            tokenserver.Path, "home", return_value=Path(self.test_home.name))
        home_patch.start()
        self.addCleanup(home_patch.stop)
        self.saved = (
            tokenserver.Handler.interaction_store,
            tokenserver.Handler.agent_status,
            getattr(tokenserver.Handler, "interaction_relay_status", "off"),
            getattr(tokenserver.Handler, "interaction_relay_reason", None),
            getattr(tokenserver.Handler, "agent_status_relay_status", "off"),
            getattr(tokenserver.Handler, "agent_status_relay_reason", None),
        )
        tokenserver.Handler.interaction_store = mock.Mock()
        tokenserver.Handler.agent_status = mock.Mock()
        tokenserver.Handler.agent_status.snapshot.return_value = {
            "v": 2, "seq": 1, "agents": {}}
        self.addCleanup(self._restore)

    def _restore(self):
        (tokenserver.Handler.interaction_store,
         tokenserver.Handler.agent_status,
         tokenserver.Handler.interaction_relay_status,
         tokenserver.Handler.interaction_relay_reason,
         tokenserver.Handler.agent_status_relay_status,
         tokenserver.Handler.agent_status_relay_reason) = self.saved

    def config(self, **changes):
        values = {
            "claude_interactions": True,
            "interaction_detail": True,
            "interaction_relay": True,
            "interaction_relay_url": "https://relay.example",
            "interaction_mailbox": self.MAILBOX,
        }
        values.update(changes)
        return VibePulseConfig(**values)

    def configure(self, config=None, secret=SECRET, environ=None,
                  relay_factory=None):
        return tokenserver._configure_interaction_relay(
            config or self.config(), secret,
            environ={"VIBEPULSE_INTERACTION_MAC_TOKEN": self.TOKEN}
            if environ is None else environ,
            relay_factory=relay_factory or self.FakeRelay,
        )

    def test_default_off_does_not_load_optional_crypto_or_change_store(self):
        store = tokenserver.Handler.interaction_store
        adapter = self.configure(
            VibePulseConfig(),
            relay_factory=lambda **_kwargs: self.fail(
                "relay dependency loaded while off"))

        self.assertIsNone(adapter)
        self.assertIs(tokenserver.Handler.interaction_store, store)
        self.assertEqual(tokenserver.Handler.interaction_relay_status, "off")
        self.assertIsNone(tokenserver.Handler.interaction_relay_reason)
        self.assertEqual(tokenserver.Handler.agent_status_relay_status, "off")
        self.assertIsNone(tokenserver.Handler.agent_status_relay_reason)

    def test_ready_relay_starts_with_only_required_public_and_secret_values(self):
        adapter = self.configure()

        self.assertTrue(adapter.started)
        self.assertEqual(adapter.kwargs["base_url"], "https://relay.example")
        self.assertEqual(adapter.kwargs["mailbox"], self.MAILBOX)
        self.assertEqual(adapter.kwargs["mac_token"], self.TOKEN)
        self.assertEqual(adapter.kwargs["device_key_hex"], self.SECRET)
        self.assertIs(adapter.kwargs["store"],
                      tokenserver.Handler.interaction_store)
        self.assertTrue(adapter.kwargs["publish_interactions"])
        self.assertFalse(adapter.kwargs["publish_agent_status"])
        self.assertEqual(tokenserver.Handler.interaction_relay_status, "ready")
        self.assertIsNone(tokenserver.Handler.interaction_relay_reason)

    def test_status_only_starts_without_providers_detail_or_store(self):
        tokenserver.Handler.interaction_store = None
        config = VibePulseConfig(
            agent_status_relay=True,
            interaction_relay_url="https://relay.example",
            interaction_mailbox=self.MAILBOX,
        )

        adapter = self.configure(config)

        self.assertTrue(adapter.started)
        self.assertIsNone(adapter.kwargs["store"])
        self.assertFalse(adapter.kwargs["publish_interactions"])
        self.assertTrue(adapter.kwargs["publish_agent_status"])
        self.assertEqual(adapter.kwargs["status_source"](), {
            "v": 2, "seq": 1, "agents": {}})
        self.assertEqual(tokenserver.Handler.interaction_relay_status, "off")
        self.assertEqual(tokenserver.Handler.agent_status_relay_status, "ready")
        self.assertIsNone(tokenserver.Handler.agent_status_relay_reason)

    def test_both_relays_share_transport_but_keep_independent_switches(self):
        adapter = self.configure(self.config(agent_status_relay=True))

        self.assertTrue(adapter.kwargs["publish_interactions"])
        self.assertTrue(adapter.kwargs["publish_agent_status"])
        self.assertEqual(tokenserver.Handler.interaction_relay_status, "ready")
        self.assertEqual(tokenserver.Handler.agent_status_relay_status, "ready")

    def test_missing_status_source_disables_only_status(self):
        tokenserver.Handler.agent_status = None
        adapter = self.configure(self.config(agent_status_relay=True))

        self.assertTrue(adapter.started)
        self.assertTrue(adapter.kwargs["publish_interactions"])
        self.assertFalse(adapter.kwargs["publish_agent_status"])
        self.assertEqual(tokenserver.Handler.interaction_relay_status, "ready")
        self.assertEqual(
            tokenserver.Handler.agent_status_relay_status, "disabled")
        self.assertEqual(
            tokenserver.Handler.agent_status_relay_reason,
            "status-source-missing")

    def test_each_missing_requirement_disables_only_the_relay(self):
        cases = (
            (self.config(claude_interactions=False), self.SECRET, {},
             "provider-required"),
            (self.config(interaction_detail=False), self.SECRET, {},
             "detail-required"),
            (self.config(), None, {}, "device-key-missing"),
            (self.config(interaction_relay_url=None), self.SECRET, {},
             "url-missing"),
            (self.config(interaction_mailbox=None), self.SECRET, {},
             "mailbox-missing"),
            (self.config(), self.SECRET, {}, "mac-token-missing"),
        )
        store = tokenserver.Handler.interaction_store
        for config, secret, environ, reason in cases:
            with self.subTest(reason=reason):
                adapter = self.configure(
                    config, secret=secret, environ=environ)
                self.assertIsNone(adapter)
                self.assertIs(tokenserver.Handler.interaction_store, store)
                self.assertEqual(
                    tokenserver.Handler.interaction_relay_status, "disabled")
                self.assertEqual(
                    tokenserver.Handler.interaction_relay_reason, reason)

    def test_missing_optional_dependency_is_a_non_secret_disabled_reason(self):
        def missing(**_kwargs):
            raise ImportError("cryptography missing /private/path")

        adapter = self.configure(relay_factory=missing)

        self.assertIsNone(adapter)
        self.assertEqual(tokenserver.Handler.interaction_relay_status,
                         "disabled")
        self.assertEqual(tokenserver.Handler.interaction_relay_reason,
                         "crypto-unavailable")
        self.assertNotIn("private", tokenserver.Handler.interaction_relay_reason)

    @unittest.skipUnless(os.name == "posix", "POSIX mode enforcement")
    def test_token_file_requires_exact_private_mode(self):
        with tempfile.TemporaryDirectory(prefix="relay-token-") as tmp:
            path = Path(tmp) / "token"
            path.write_text(self.TOKEN + "\n", encoding="utf-8")
            path.chmod(0o644)
            self.assertIsNone(tokenserver._read_interaction_mac_token(
                path=path, environ={}))
            path.chmod(0o600)
            self.assertEqual(tokenserver._read_interaction_mac_token(
                path=path, environ={}), self.TOKEN)

    def test_noncanonical_role_tokens_are_rejected_before_factory(self):
        invalid = (
            "short",
            self.TOKEN + "=",
            "A" * 42,
            "A" * 44,
            "é" * 43,
        )
        for value in invalid:
            with self.subTest(value=value):
                adapter = self.configure(
                    environ={"VIBEPULSE_INTERACTION_MAC_TOKEN": value},
                    relay_factory=lambda **_kwargs: self.fail(
                        "invalid token reached relay factory"))
                self.assertIsNone(adapter)
                self.assertEqual(
                    tokenserver.Handler.interaction_relay_status,
                    "disabled")
                self.assertEqual(
                    tokenserver.Handler.interaction_relay_reason,
                    "mac-token-missing")


class ValueMultipleIntegrationTests(unittest.TestCase):
    """The value block, end to end through the transcript scanner."""

    def setUp(self):
        self.previous_cache = tokenserver._file_cache
        tokenserver._file_cache = {}
        self.previous_plan = tokenserver._claude_plan
        self.previous_codex_plan = tokenserver._codex_plan
        self.previous_override = tokenserver._plan_costs
        tokenserver._claude_plan = "max5x"
        tokenserver._codex_plan = None
        tokenserver._plan_costs = {"claude": 100.0}
        # Point the Codex scan at an empty tree so a developer machine that
        # happens to have ~/.codex cannot leak real usage into these figures.
        self.codex_dir = tempfile.TemporaryDirectory()
        self.previous_codex_root = codex_usage.DEFAULT_SESSIONS_DIR
        codex_usage.DEFAULT_SESSIONS_DIR = Path(self.codex_dir.name)
        codex_usage.reset_cache()

    def tearDown(self):
        tokenserver._file_cache = self.previous_cache
        tokenserver._claude_plan = self.previous_plan
        tokenserver._codex_plan = self.previous_codex_plan
        tokenserver._plan_costs = self.previous_override
        codex_usage.DEFAULT_SESSIONS_DIR = self.previous_codex_root
        codex_usage.reset_cache()
        self.codex_dir.cleanup()

    @staticmethod
    def _line(message_id, model="claude-opus-5", cache_read=1_000_000):
        return json.dumps({
            "timestamp": datetime.now().astimezone().isoformat(),
            "sessionId": "session-a",
            "requestId": f"request-{message_id}",
            "message": {
                "id": message_id,
                "model": model,
                "usage": {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_input_tokens": cache_read,
                },
            },
        }) + "\n"

    def test_payload_carries_a_priced_value_block(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            projects = Path(temp_dir)
            (projects / "a.jsonl").write_text(self._line("one"))
            value = tokenserver._compute(projects)["value"]
        # 1M Opus 5 cache-read tokens: 5.00 x 0.10 = $0.50
        self.assertEqual(value["value_usd"], 0.5)
        self.assertEqual(value["state"], "ok")
        self.assertEqual(value["plan_usd"], 100.0)
        self.assertEqual(value["cost_source"], "configured")

    def test_duplicate_records_are_deduplicated_in_dollars_too(self):
        """The reason price rides on the record, not on a per-file sum.

        Claude Code writes the same assistant record into more than one
        transcript (a session and its subagent log). _compute already
        deduplicates tokens by (message id, requestId); value has to ride the
        very same dedup or the multiple silently inflates with every
        duplicated record.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            projects = Path(temp_dir)
            line = self._line("shared")
            (projects / "a.jsonl").write_text(line)
            (projects / "b.jsonl").write_text(line)
            snapshot = tokenserver._compute(projects)
        self.assertEqual(snapshot["monthTokens"], 1_000_000)
        self.assertEqual(snapshot["value"]["value_usd"], 0.5)

    def test_distinct_records_accumulate(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            projects = Path(temp_dir)
            (projects / "a.jsonl").write_text(
                self._line("one") + self._line("two"))
            value = tokenserver._compute(projects)["value"]
        self.assertEqual(value["value_usd"], 1.0)

    def test_unpriceable_model_suppresses_the_multiple(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            projects = Path(temp_dir)
            (projects / "a.jsonl").write_text(
                self._line("future", model="claude-something-6"))
            value = tokenserver._compute(projects)["value"]
        self.assertEqual(value["state"], "partial")
        self.assertIsNone(value["multiple"])
        self.assertEqual(value["unpriced_token_share"], 1.0)

    def test_value_is_absent_from_the_firmware_contract_when_unknown(self):
        """An unset plan cost must dash the multiple, not invent one."""
        tokenserver._claude_plan = None
        tokenserver._plan_costs = {}
        with tempfile.TemporaryDirectory() as temp_dir:
            projects = Path(temp_dir)
            (projects / "a.jsonl").write_text(self._line("one"))
            value = tokenserver._compute(projects)["value"]
        self.assertEqual(value["state"], "no_plan_cost")
        self.assertIsNone(value["multiple"])
        self.assertEqual(value["value_usd"], 0.5)

class LogRotationTests(unittest.TestCase):
    """_maybe_rotate_own_log: truncate only the launchd log, only over the
    cap, and preserve the tail -- without ever touching a file stderr does
    not own."""

    def _big_file(self, tmp):
        path = Path(tmp) / "torget-tokenserver.log"
        filler = b"x" * (tokenserver._LOG_CAP_BYTES + 4096)
        path.write_bytes(filler[:-8] + b"SVANSEN\n")
        return path

    def test_rotates_when_stderr_is_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._big_file(tmp)
            fd = os.open(path, os.O_WRONLY | os.O_APPEND)
            try:
                rotated = tokenserver._maybe_rotate_own_log(
                    path, stderr_fd=fd)
            finally:
                os.close(fd)

            self.assertTrue(rotated)
            self.assertEqual(path.stat().st_size, 0)
            old = path.with_name(path.name + ".old")
            tail = old.read_bytes()
            self.assertEqual(len(tail), tokenserver._LOG_TAIL_KEEP_BYTES)
            self.assertTrue(tail.endswith(b"SVANSEN\n"))

    def test_rotation_holds_the_logging_handler_locks(self):
        # A log line between the tail read and the truncation would be
        # erased from BOTH files -- the rotation must hold the handler locks
        # so logging writes cannot interleave.
        class CountingHandler(logging.Handler):
            def __init__(self):
                super().__init__()
                self.acquisitions = 0

            def acquire(self):
                self.acquisitions += 1
                super().acquire()

            def emit(self, record):
                pass

        counting = CountingHandler()
        root = logging.getLogger()
        root.addHandler(counting)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = self._big_file(tmp)
                fd = os.open(path, os.O_WRONLY | os.O_APPEND)
                try:
                    rotated = tokenserver._maybe_rotate_own_log(
                        path, stderr_fd=fd)
                finally:
                    os.close(fd)
            self.assertTrue(rotated)
            self.assertGreaterEqual(counting.acquisitions, 1)
        finally:
            root.removeHandler(counting)

    def test_terminal_run_never_touches_the_file(self):
        # stderr_fd=2 is the test runner's stderr, not the file -- the
        # fstat/stat guard must refuse, whatever the size.
        with tempfile.TemporaryDirectory() as tmp:
            path = self._big_file(tmp)
            size_before = path.stat().st_size
            self.assertFalse(
                tokenserver._maybe_rotate_own_log(path, stderr_fd=2))
            self.assertEqual(path.stat().st_size, size_before)

    def test_under_cap_and_missing_file_are_noops(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "liten.log"
            path.write_bytes(b"kort\n")
            fd = os.open(path, os.O_WRONLY | os.O_APPEND)
            try:
                self.assertFalse(
                    tokenserver._maybe_rotate_own_log(path, stderr_fd=fd))
            finally:
                os.close(fd)
            self.assertEqual(path.read_bytes(), b"kort\n")

            self.assertFalse(tokenserver._maybe_rotate_own_log(
                Path(tmp) / "finns-inte.log", stderr_fd=2))


class SourceFingerprintTests(unittest.TestCase):
    def test_fingerprint_normalizes_windows_and_posix_newlines(self):
        with tempfile.TemporaryDirectory() as tmp:
            lf = Path(tmp) / "lf.py"
            crlf = Path(tmp) / "crlf.py"
            lf.write_bytes(b"one\ntwo\n")
            crlf.write_bytes(b"one\r\ntwo\r\n")
            self.assertEqual(
                tokenserver._normalized_source_bytes(lf),
                tokenserver._normalized_source_bytes(crlf))

    def test_fingerprint_is_stable_and_served_on_root(self):
        first = tokenserver._read_source_fingerprint()
        self.assertRegex(first, r"^[0-9a-f]{12}$")
        self.assertEqual(first, tokenserver._read_source_fingerprint())

        handler = tokenserver.Handler.__new__(tokenserver.Handler)
        handler.path = "/"
        handler._send = mock.Mock()
        handler.do_GET()
        payload = handler._send.call_args.args[1]
        self.assertEqual(payload["srcFingerprint"], tokenserver._SERVER_SRC)


class LogRotationWatchTests(unittest.TestCase):
    def test_watch_keeps_checking_until_stopped(self):
        # The start-up rotation is not enough for a long-lived process --
        # the watch must look again and again and die cleanly on the stop
        # signal.
        stop = threading.Event()
        calls = []
        with mock.patch.object(tokenserver, "_maybe_rotate_own_log",
                               side_effect=lambda: calls.append(1)):
            watcher = threading.Thread(
                target=tokenserver._run_log_rotation_watch,
                args=(stop,), kwargs={"interval_s": 0.01}, daemon=True)
            watcher.start()
            for _ in range(200):
                if len(calls) >= 2:
                    break
                time.sleep(0.01)
            stop.set()
            watcher.join(timeout=2)
        self.assertGreaterEqual(len(calls), 2)
        self.assertFalse(watcher.is_alive())


class ProbeTransitionLogTests(unittest.TestCase):
    """The transition log: one line when the probe status changes, silence
    while the same state stands -- the log file must stay readable over
    weeks."""

    def test_status_change_logs_once_then_stays_quiet(self):
        with mock.patch.object(tokenserver, "_probe_status",
                               "usage_http_401"), \
                mock.patch.object(tokenserver, "_probe_status_logged", None), \
                mock.patch.object(tokenserver, "_last_limits", None), \
                mock.patch.object(tokenserver, "_last_probed", 0.0), \
                mock.patch.object(tokenserver, "_limits_refreshing", False), \
                mock.patch.object(tokenserver, "_probe_failure_streak", 0), \
                mock.patch.object(tokenserver, "_probe_limits",
                                  return_value=None):
            with self.assertLogs("tokenserver", level="INFO") as captured:
                tokenserver._refresh_limits()
            self.assertIn("start -> usage_http_401",
                          "\n".join(captured.output))

            with self.assertNoLogs("tokenserver"):
                tokenserver._refresh_limits()

    def test_probe_crash_replaces_stale_ok_status_and_logs_once(self):
        # If the probe crashed before setting a status, "usage_http_200 +
        # ok" used to stand and lie while the values vanished -- the crash
        # must become a status of its own (visible on GET / and in the
        # smoke test) with a traceback once per episode.
        with mock.patch.object(tokenserver, "_probe_status",
                               "usage_http_200 + ok"), \
                mock.patch.object(tokenserver, "_probe_status_logged",
                                  "usage_http_200 + ok"), \
                mock.patch.object(tokenserver, "_last_limits", None), \
                mock.patch.object(tokenserver, "_last_probed", 0.0), \
                mock.patch.object(tokenserver, "_limits_refreshing", False), \
                mock.patch.object(tokenserver, "_probe_failure_streak", 0), \
                mock.patch.object(tokenserver, "_probe_limits",
                                  side_effect=RuntimeError("boom")):
            with self.assertLogs("tokenserver", level="INFO") as captured:
                tokenserver._refresh_limits()
            out = "\n".join(captured.output)
            self.assertEqual(tokenserver._probe_status,
                             "probe_crashed: RuntimeError")
            self.assertIn("crashed", out)
            self.assertIn("-> probe_crashed: RuntimeError", out)

            # The same crash again: the same episode, no new line.
            with self.assertNoLogs("tokenserver"):
                tokenserver._refresh_limits()

    def test_recovery_is_a_transition_too(self):
        with mock.patch.object(tokenserver, "_probe_status",
                               "usage_http_200 + ok"), \
                mock.patch.object(tokenserver, "_probe_status_logged",
                                  "usage_http_401"), \
                mock.patch.object(tokenserver, "_last_limits", None), \
                mock.patch.object(tokenserver, "_last_probed", 0.0), \
                mock.patch.object(tokenserver, "_limits_refreshing", False), \
                mock.patch.object(tokenserver, "_probe_failure_streak", 3), \
                mock.patch.object(tokenserver, "_probe_limits",
                                  return_value={"weekPct": 60.0}):
            with self.assertLogs("tokenserver", level="INFO") as captured:
                tokenserver._refresh_limits()
            self.assertIn("usage_http_401 -> usage_http_200 + ok",
                          "\n".join(captured.output))


class GrokEndpointTests(unittest.TestCase):
    """Exercise the real HTTP route and ingress guards without external I/O."""
    def setUp(self):
        from . import grok_monitor
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patcher = mock.patch.object(grok_monitor, 'state_dir',
                                    return_value=Path(self.temp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.monitor = grok_monitor.GrokMonitor('bots')

        class LocalHandler(tokenserver.Handler):
            grok_monitor = self.monitor

            def log_message(self, *_args):
                return

        self.handler = LocalHandler
        self.poll = mock.patch.object(LocalHandler, '_record_panel_poll')
        self.record = self.poll.start()
        self.addCleanup(self.poll.stop)
        self.port = 8737

    def test_subscription_plan_forms_on_endpoint(self):
        self.monitor.source = 'plan'
        path = Path(self.temp.name) / 'grok.json'
        forms = [({'usedPct': 42}, False, 42),
                 ({'window': 'weekly', 'used': 12, 'limit': 10}, True, 100),
                 ({'window': 'daily', 'limit': 10, 'estimateFrom': 'bots'}, True, 0)]
        for fields, estimated, percentage in forms:
            path.write_text(json.dumps({'v': 1, **fields}), encoding='utf-8')
            status, data = self.request()
            self.assertEqual(status, 200)
            self.assertEqual(data['source'], 'plan')
            self.assertEqual(data['estimated'], estimated)
            self.assertEqual(data['usedPct'], percentage)

    def request(self, method='GET', path='/api/grok', body=None, headers=None):
        # Run BaseHTTPRequestHandler's actual HTTP parser and response writer
        # over bytes, without requiring a local socket or any external network.
        body = (body or '').encode('utf-8')
        headers = {'Host': f'127.0.0.1:{self.port}',
                   'Content-Length': str(len(body)), **(headers or {})}
        raw = (f'{method} {path} HTTP/1.0\r\n' +
               ''.join(f'{key}: {value}\r\n' for key, value in headers.items()) +
               '\r\n').encode() + body
        output = bytearray()

        class Transport:
            def makefile(self, *_args):
                return io.BytesIO(raw)

            def sendall(self, data):
                output.extend(data)

            def gettimeout(self):
                return None

            def settimeout(self, _timeout):
                return

        self.handler(Transport(), ('127.0.0.1', 10000),
                     mock.Mock(server_address=('127.0.0.1', self.port)))
        head, payload = bytes(output).split(b'\r\n\r\n', 1)
        return int(head.split()[1]), json.loads(payload)

    def post(self, headers=None, body=None):
        return self.request('POST', '/api/grok/bots',
                            body if body is not None else json.dumps({
                                'v': 1, 'bot': 'Research', 'state': 'waiting'}),
                            {'Content-Type': 'application/json', **(headers or {})})

    def test_enabled_and_disabled_get_post_and_panel_poll(self):
        self.assertEqual(self.post()[0], 200)
        code, data = self.request()
        self.assertEqual(code, 200)
        self.assertEqual(data['bots'][0]['state'], 'waiting')
        self.assertEqual(data['active'], 1)
        self.record.assert_not_called()
        self.handler.grok_monitor = None
        self.assertEqual(self.request(), (200, {'v': 1, 'enabled': False}))
        self.assertEqual(self.post()[0], 404)

    def test_ingress_guards(self):
        for headers, code in (({'Origin': 'https://example.com'}, 403),
                              ({'Origin': ''}, 403),
                              ({'Host': 'attacker.example'}, 403),
                              ({'Host': '127.0.0.1:1'}, 403),
                              ({'Content-Type': 'text/plain'}, 415)):
            with self.subTest(headers=headers):
                self.assertEqual(self.post(headers)[0], code)
        with mock.patch.object(self.handler, '_is_loopback', return_value=False):
            self.assertEqual(self.post()[0], 403)
        for body in ('{}', '{bad', json.dumps({'v': 1, 'bot': 'a', 'state': 'done',
                                            'extra': 1}), ' ' * 1025):
            with self.subTest(body=body[:50]):
                self.assertEqual(self.post(body=body)[0], 400)
        self.assertEqual(self.monitor.store.snapshot()['botCount'], 0)

    def test_grok_options_default_off_and_environment(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            args = tokenserver._build_arg_parser().parse_args([])
            self.assertFalse(args.grok)
            self.assertEqual(args.grok_source, 'auto')
            self.assertIsNone(tokenserver.Handler.grok_monitor)
        with mock.patch.dict(os.environ, {'VIBEPULSE_GROK': '1',
                                         'VIBEPULSE_GROK_SOURCE': 'manual'}):
            args = tokenserver._build_arg_parser().parse_args([])
            self.assertTrue(args.grok)
            self.assertEqual(args.grok_source, 'manual')
            args = tokenserver._build_arg_parser().parse_args(['--grok-source', 'bots'])
            self.assertEqual(args.grok_source, 'bots')

    def test_root_summary_has_only_safe_fields(self):
        self.post()
        handler = tokenserver.Handler.__new__(tokenserver.Handler)
        handler.grok_monitor = self.monitor
        handler.agent_status = mock.Mock()
        data = handler._root_payload()
        self.assertIn('/api/grok', data['endpoints'])
        self.assertEqual(data['grok'], {'enabled': True, 'source': 'bots',
                                        'stale': False, 'botCount': 1})

class ReviewDefaultsTests(unittest.TestCase):
    def test_parser_defaults_and_validation(self):
        parser = tokenserver._build_arg_parser()
        args = parser.parse_args([])
        self.assertEqual(args.bind, "127.0.0.1")
        self.assertFalse(args.claude_oauth_probe)
        self.assertEqual(args.codex_limits_interval, 180)
        args = parser.parse_args(["--bind", "0.0.0.0", "--allow-panel",
                                  "192.168.1.42", "--codex-limits-interval", "120"])
        self.assertEqual(args.allow_panel, ["192.168.1.42"])
        self.assertEqual(args.bind, "0.0.0.0")
        for options in (["--bind", "invalid"], ["--codex-limits-interval", "30"]):
            with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
                parser.parse_args(options)

    def test_panel_env_default_and_explicit_override(self):
        with mock.patch.dict(os.environ, {"VIBEPULSE_PANEL_IP": "192.168.1.42"}):
            parser = tokenserver._build_arg_parser()
            self.assertEqual(parser.parse_args([]).allow_panel, ["192.168.1.42"])
            self.assertEqual(parser.parse_args(["--allow-panel", "192.168.1.43"]).allow_panel,
                             ["192.168.1.43"])
        with mock.patch.dict(os.environ, {"VIBEPULSE_PANEL_IP": "invalid"}):
            with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
                tokenserver._build_arg_parser().parse_args([])

    def test_probe_off_does_not_touch_credentials_or_network(self):
        with mock.patch.object(tokenserver, "_claude_oauth_probe_enabled", False), \
                mock.patch.object(tokenserver, "_read_oauth_candidates") as read, \
                mock.patch.object(tokenserver, "_probe_limits") as probe:
            self.assertIsNone(tokenserver.get_limits())
            read.assert_not_called()
            probe.assert_not_called()

    def test_client_filter_rejects_before_dispatch(self):
        server = object.__new__(tokenserver.BoundedThreadingHTTPServer)
        server.allowed_ips = frozenset([tokenserver.ipaddress.ip_address("192.168.1.42")])
        server._worker_slots = threading.BoundedSemaphore(1)
        with mock.patch.object(tokenserver.ThreadingHTTPServer, "process_request") as dispatch, \
                mock.patch.object(server, "shutdown_request") as shutdown:
            request = mock.Mock()
            server.process_request(request, ("192.168.1.43", 123))
            self.assertIn(b"403 Forbidden", request.sendall.call_args.args[0])
            shutdown.assert_called_once()
            dispatch.assert_not_called()
            server.process_request(request, ("127.0.0.1", 123))
            dispatch.assert_called_once()
            server._worker_slots.release()
            server.process_request(request, ("192.168.1.42", 123))
            self.assertEqual(dispatch.call_count, 2)
            server._worker_slots.release()
            dispatch.reset_mock()
            server.process_request(request, ("::ffff:192.168.1.42", 123))
            dispatch.assert_called_once()
            server._worker_slots.release()
            dispatch.reset_mock()
            server.process_request(request, ("::ffff:192.168.1.43", 123))
            dispatch.assert_not_called()

    def test_bridge_presence_and_missing_windows(self):
        cache = mock.Mock()
        cache.latest.return_value = None
        window = {"fresh": True, "resets_at": 2000, "pct": 42, "at": 1000}
        stale = {"fresh": False, "resets_at": 2000, "pct": 42, "at": 1000}
        cases = [
            ({"status": "fresh", "windows": {"five_hour": window}},
             (True, False, True)),
            (None, (False, True, True)),
            ({"status": "stale", "windows": {"five_hour": stale,
                                              "seven_day": stale}},
             (False, False, False)),
        ]
        for summary, expected in cases:
            with self.subTest(summary=summary), mock.patch.object(
                    tokenserver, "_read_claude_statusline", return_value=summary):
                flags = {}
                result = tokenserver._merge_claude_statusline(
                    {}, cache, 1000, flags=flags)
                self.assertEqual(tuple(flags[k] for k in (
                    "claudeCodeActive", "sessionMissing", "weekMissing")), expected)
                if summary and summary.get("status") == "fresh":
                    self.assertEqual(result["sessionPct"], 42)
                    self.assertEqual(result["sessionSource"], "statusline")
                if summary is None:
                    self.assertEqual(result, {})


if __name__ == "__main__":
    unittest.main()
