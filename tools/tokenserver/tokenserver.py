#!/usr/bin/env python3
"""The token meter's service: Claude Code usage as flat JSON over the LAN.

Scans the session logs in ~/.claude/projects/**/*.jsonl (the same source
the ccusage family of usage tools reads), sums tokens per day and serves
the glance pattern's contract on /api/tokens:

    {"v": 2, "dayTokens": ..., "dayTokensPerHour": ..., "daySessions": ...,
     "monthTokens": ...}

Design rules, inherited from Solelkollen's /api/glance:
  * Flat JSON, numbers not strings, and a rate (dayTokensPerHour, the last
    hour's burn rate) so the screen can tick locally between fetches.
  * No secrets in the response and no authentication: the figures describe
    token volume, never content. The service binds to the LAN -- do not
    expose it outside the home.
  * Errors answer {"error": "..."} -- the screen's parser rejects that form
    by contract and keeps its last good values.

"Tokens" are all that passed through the model: in + out + cache write +
cache read -- the only figure that honestly describes how much was ground.
Duplicate rows (same message.id + requestId, which appear when sessions
are resumed) count once, the same dedup the usage tools do.

Incremental: files with unchanged (mtime, size) are reused from the cache,
and files older than the turn of the month are skipped entirely. A full
first scan takes a few seconds; after that every answer is effectively
immediate. The aggregate is recomputed at most every 30 s regardless of
the fetch rate.

Run:       python3 tokenserver.py [--port 8737] [--dir ~/.claude/projects]
Autostart: see README.md next to this file (a launchd plist is included).
"""

import argparse
import base64
import hashlib
import ipaddress
import json
import logging
import math  # noqa: F401 -- accessed by extracted modules
import os
import queue  # noqa: F401 -- accessed by extracted modules
import re
import select  # noqa: F401 -- accessed by extracted modules
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.request  # noqa: F401 -- accessed by extracted modules
import weakref
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: F401
from pathlib import Path

# The probe lock is taken with different system calls on different
# platforms; neither module exists on both. The import must not take the
# whole service down -- without a lock the behaviour is what it was before
# the lock existed, not "does not start at all".
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # macOS/Linux
    msvcrt = None

if __package__:
    from .discovery import DiscoveryAdvertiser
    from .agent_status import AgentStatusService
    from .codex_command import resolve_codex_executable
    from .codex_interactions import (
        codex_permission_response,  # noqa: F401
        codex_question_result,  # noqa: F401
        normalize_codex_permission,  # noqa: F401
        normalize_codex_question,  # noqa: F401
    )
    from .codex_rollout import codex_rollout_rate_limits, observation_timestamp
    from .github_monitor import GitHubMonitor, disabled_snapshot, normalize_repo
    from .grok_monitor import GrokMonitor, grok_snapshot
    from .lovable_monitor import LovableMonitor
    from .lovable_browser import LovableBrowserBridge
    from .lovable_monitor import disabled_snapshot as lovable_disabled_snapshot
    from .interactions import InteractionStore
    from .max_tracker import MaxTrackerStore
    from .publisher import Publisher
    from .quota_cache import CachedQuota, QuotaCache
    from .usage_history import Forecast, UsageHistory
    from .vibepulse_config import (
        ConfigError,
        VibePulseConfig,
        config_lock,
        load_config,
        save_config,
    )
    from . import codex_usage, interactions, statusline_bridge, value_meter
else:  # run directly: python3 tools/tokenserver/tokenserver.py
    from discovery import DiscoveryAdvertiser
    from agent_status import AgentStatusService
    from codex_command import resolve_codex_executable  # noqa: F401
    from codex_interactions import (
        codex_permission_response,  # noqa: F401
        codex_question_result,  # noqa: F401
        normalize_codex_permission,  # noqa: F401
        normalize_codex_question,  # noqa: F401
    )
    from codex_rollout import codex_rollout_rate_limits, observation_timestamp
    from github_monitor import GitHubMonitor, disabled_snapshot, normalize_repo
    from grok_monitor import GrokMonitor, grok_snapshot  # noqa: F401
    from lovable_monitor import LovableMonitor
    from lovable_browser import LovableBrowserBridge
    from lovable_monitor import disabled_snapshot as lovable_disabled_snapshot  # noqa: F401
    from interactions import InteractionStore
    from max_tracker import MaxTrackerStore
    from publisher import Publisher
    from quota_cache import CachedQuota, QuotaCache  # noqa: F401
    from usage_history import Forecast, UsageHistory  # noqa: F401
    from vibepulse_config import (
        ConfigError,
        VibePulseConfig,
        config_lock,
        load_config,
        save_config,
    )
    import codex_usage
    import interactions
    import statusline_bridge
    import value_meter

RECOMPUTE_EVERY_S = 30
# How long the warm-up thread waits for a scan that an early HTTP request
# managed to start before it, before it gives up on the log line.
FIRST_SCAN_WAIT_S = 600
LIMITS_EVERY_S = 240  # the rate-limit probe: 15 calls/h -- the account's
                      # bucket is shared with Claude Code itself, and the
                      # quota moves slowly; the panel's 30 s polls get the
                      # cached answer at once anyway
AUTH_RECOVERY_EVERY_S = 15.0  # local token check; no upstream while waiting
CLAUDE_CREDENTIAL_WARNING_S = 30 * 60
CLAUDE_PLAN_USAGE_FRESH_S = 20 * 60
# The Claude Code statusLine bridge (tools/tokenserver/statusline_bridge.py)
# leaves the account's session and week windows in the state directory on
# every assistant message. While both are fresh the OAuth probe is only a
# cross-check and runs at this slower cadence instead of LIMITS_EVERY_S --
# the account's rate-limit bucket is shared with Claude Code itself.
STATUSLINE_FRESH_S = statusline_bridge.FRESH_S
PROBE_WHEN_BRIDGED_S = 1800
CLAUDE_PLAN_USAGE_MAX_BYTES = 2 * 1024 * 1024
HTTP_MAX_WORKERS = 32
JSON_BODY_TIMEOUT_S = 2.0
# Draining an unread, announced body before an early rejection. Shares
# the deadline with _reject_busy (0.05 s) but not the byte cap: that one
# drains at most 8 KiB of *headers* and stops at \r\n\r\n, while this
# drain covers the announced body and has its own, larger cap.
REQUEST_DRAIN_LIMIT = 64 * 1024
REQUEST_DRAIN_TIMEOUT_S = 0.05

# Which token sources and system calls exist depends on the platform, not
# on configuration. The tests patch the constant to run the Windows
# branches on a Mac.
_IS_WINDOWS = sys.platform == "win32"
_claude_plan_usage_status = "not_checked"
# The statusLine bridge sample: content-free status word for GET / and
# the transition log (not_installed / missing / unreadable / invalid /
# empty / stale / fresh) and the last summary served. The file is under
# 64 KiB and read once per 30 s poll, so it is parsed every time: a
# parse cache keyed on (mtime, size) missed a rewrite on Windows CI, where
# two writes in one tick shared both.
_claude_statusline_status = "not_checked"
_claude_statusline_logged = None
_claude_statusline_view = {"status": "not_checked", "ageS": None,
                           "claudeCodeVersion": None,
                           "claudeCodeActive": False,
                           "sessionMissing": True, "weekMissing": True}
_claude_statusline_bridged = False
_claude_statusline_lock = threading.Lock()
# Tests point this at a file that does not exist so a bridge installed on
# the developer's own machine never leaks into snapshot assertions.
_claude_statusline_path_override = None


def _state_dir():
    """The service's state directory -- the lock, cache, history, tracker.

    ``~/Library/Application Support`` is the macOS convention; the Windows
    counterpart is ``%LOCALAPPDATA%``. The paths DO work literally on
    Windows (``Path.home()`` resolves), but would put a ``Library`` tree in
    the user profile that nothing else on the machine recognizes.
    """
    if _IS_WINDOWS:
        local_app_data = os.environ.get("LOCALAPPDATA")
        base = (Path(local_app_data) if local_app_data
                else Path.home() / "AppData" / "Local")
        return base / "VibePulse"
    return Path.home() / "Library" / "Application Support" / "VibePulse"


if __package__:
    from . import claude_probe as _split_claude
else:
    import claude_probe as _split_claude

_claude_plan_usage_path = _split_claude._claude_plan_usage_path


_read_claude_plan_usage = _split_claude._read_claude_plan_usage


_claude_statusline_path = _split_claude._claude_statusline_path


_read_claude_statusline = _split_claude._read_claude_statusline


_valid_epoch_after = _split_claude._valid_epoch_after


_valid_pct = _split_claude._valid_pct


_window_wins = _split_claude._window_wins


_covers = _split_claude._covers


_merge_claude_statusline = _split_claude._merge_claude_statusline


def _log_dir():
    """The log directory. macOS has ~/Library/Logs; Windows has no log
    convention of its own for user services, so the log lives in the state
    tree."""
    return Path.home() / "Library" / "Logs" if not _IS_WINDOWS else (
        _state_dir() / "Logs")

# Diagnostics go through logging to stderr with timestamps (basicConfig in
# main; launchd collects both streams in the log file, see the plist). The
# rule is TRANSITIONS, not states: a status change is logged once and then
# it is quiet until the state changes again -- the file must stay readable
# over weeks.
log = logging.getLogger("tokenserver")

# The log file under launchd (the plist's StandardOut/ErrorPath).
# ~/Library/Logs survives a reboot and shows in the Console app -- /tmp did
# neither. launchd has no rotation of its own, so the server does it at
# start: see _maybe_rotate_own_log.
DEFAULT_LOG_PATH = _log_dir() / "torget-tokenserver.log"
_LOG_CAP_BYTES = 5 * 1024 * 1024
_LOG_TAIL_KEEP_BYTES = 256 * 1024


def _maybe_rotate_own_log(path=None, stderr_fd=2):
    """Truncate the log file at start once it has grown past the cap, with
    the tail preserved in <name>.old.

    Only when stderr actually IS the file (the launchd case): the fstat/stat
    comparison protects terminal runs from touching a file they do not
    write to. Truncation rather than rename: launchd keeps the fd open with
    O_APPEND, so a rename would only have made the process keep writing
    into the moved file while the new one stayed empty.

    The whole read-copy-truncate sequence is held under the root logger's
    handler lock (an RLock -- our own "rotated" line can still be written),
    so a log line from another thread cannot land between the tail read
    and the truncation and be erased from both files. Raw stderr writes
    (the agent_status diagnostics) go outside the lock; the remaining
    window is milliseconds against a throttled line per 30 s, once per
    5 MB."""
    path = Path(path) if path else DEFAULT_LOG_PATH
    try:
        st = path.stat()
    except OSError:
        return False  # no file (terminal run, fresh install)
    handlers = list(logging.getLogger().handlers)
    for handler in handlers:
        handler.acquire()
    try:
        if st.st_size <= _LOG_CAP_BYTES:
            return False
        own = os.fstat(stderr_fd)
        if (own.st_dev, own.st_ino) != (st.st_dev, st.st_ino):
            return False
        with open(path, "rb+") as fh:
            fh.seek(max(0, st.st_size - _LOG_TAIL_KEEP_BYTES))
            tail = fh.read()  # reads to the ACTUAL EOF -- newer lines too
            path.with_name(path.name + ".old").write_bytes(tail)
            fh.truncate(0)
        log.info("log file rotated (%d bytes > the cap %d; the tail is in "
                 "%s.old)", st.st_size, _LOG_CAP_BYTES, path.name)
        return True
    except Exception:
        # Rotation must never take the service down; that it failed must show.
        log.warning("log rotation of %s failed", path, exc_info=True)
        return False
    finally:
        for handler in reversed(handlers):
            handler.release()


_LOG_ROTATE_CHECK_S = 3600.0


def _run_log_rotation_watch(stop_event, interval_s=None):
    """Hourly rotation watch: the start-up rotation is not enough for a
    long-lived process -- a persistently failing sub-service could otherwise
    write past the cap until an unrelated restart happens to clean up. The
    same fstat guard as at start, so terminal runs stay untouched; the
    thread sleeps the rest of the time."""
    interval = _LOG_ROTATE_CHECK_S if interval_s is None else interval_s
    while not stop_event.wait(interval):
        _maybe_rotate_own_log()


def _read_server_rev():
    """The git revision actually serving -- makes 'the wrong code is running'
    visible in one curl instead of an hour of process archaeology."""
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5,
            cwd=os.path.dirname(os.path.abspath(__file__)),
        ).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def _normalized_source_bytes(path):
    """Return UTF-8 source with platform checkout newlines normalized."""
    return path.read_text(encoding="utf-8").encode("utf-8")


def _read_source_fingerprint():
    """Content hash of the service's source files, taken at start. The rev
    is not enough for "is the server running what lies here?": a dirty
    worktree, or an edit AFTER the process started, shares HEAD with the
    checkout and lets the rev comparison lie "current". The smoke test
    recomputes the same hash from disk and compares. test_* and smoke.py
    are not included -- the service never loads them, and an edited smoke
    must not look like an outdated server."""
    try:
        digest = hashlib.sha256()
        base = Path(os.path.dirname(os.path.abspath(__file__)))
        for f in sorted(base.glob("*.py")):
            if f.name.startswith("test_") or f.name == "smoke.py":
                continue
            digest.update(f.name.encode())
            # Text mode normalizes CRLF/LF so one source revision has the
            # same provenance fingerprint on Windows, macOS, and Linux.
            digest.update(_normalized_source_bytes(f))
        return digest.hexdigest()[:12]
    except Exception:
        return "unknown"


_SERVER_REV = _read_server_rev()
_SERVER_SRC = _read_source_fingerprint()
_SERVER_STARTED = datetime.now().astimezone().isoformat(timespec="seconds")
MAX_TRACKER_BACKFILL_TICK_S = 0.5  # same cadence as agent_status.POLL_S
# Claude never carries the window's minute count in the clear (only the
# names "5h"/"7d") -- unlike Codex, whose rate-limits snapshot has
# window_minutes right in the JSON (see _codex_window below). These two
# are the plan contract's fixed counterparts, classified by the same
# >600-minute rule MaxTrackerStore.observe_quota already uses.
MAX_TRACKER_CLAUDE_SESSION_MINUTES = 300   # 5 hours
MAX_TRACKER_CLAUDE_WEEK_MINUTES = 10080    # 7 days

# (day, ts, tokens, session, key, usd, unpriced) per usage-bearing log row.
# The first five are the minimum the day/month/rate/session aggregates need.
# The last two are the row's list-price value, carried PER ROW rather than as
# a per-file sum, so the (message id, requestId) dedup in _compute covers
# dollars exactly as it covers tokens -- Claude Code writes the same record
# into more than one transcript, and a duplicate must not be counted twice in
# either currency.
_cache_lock = threading.Lock()
_file_cache = {}   # path -> stat, parsed offset, month and compact records

# The value multiple's denominator and price table. Subscription prices are
# not in any API price list and no API reports which plan you are on, so the
# operator states what they pay, per provider: --plan claude=200 --plan
# codex=20. No allowlist of plan names -- Team, Enterprise, annual billing,
# EDU and VAT-inclusive pricing all exist and none of them fit a fixed table.
# --claude-plan/--codex-plan still select the Max Tracker badge, and their
# list prices remain the fallback when nothing is declared.
_claude_plan = None
_codex_plan = None
_plan_costs = {}
_price_table = None
_last_result = None
_last_computed = 0.0
_snapshot_refreshing = False
# When the latest SUCCESSFUL recompute finished (monotonic). None until the
# first scan has completed: that is what separates "placeholder" from
# "frozen figures" in the usageTotals block below.
_last_result_at = None
_SERVER_STARTED_MONO = time.monotonic()
# The recompute's health: if _compute crashes the previous snapshot keeps
# being served -- correct, but it must not happen SILENTLY (the figures
# would freeze forever and look fresh). failing_since drives
# usageComputeOk on GET / and the smoke test's FAIL; the log gets the
# transition plus a throttled error.
# None = never logged. Not 0.0: time.monotonic() counts from boot, so on a
# freshly started machine "now - 0.0" is LESS than the throttle window and
# the first error would be swallowed -- CI's fresh VM tripped exactly that.
_compute_failing_since = None
_last_compute_error_logged = None
_history_lock = threading.Lock()
_default_usage_history = None
_quota_cache_lock = threading.Lock()
_default_quota_cache = None
_quota_writer_lock = threading.Lock()
_quota_writers = weakref.WeakKeyDictionary()


def _get_usage_history(path=None):
    global _default_usage_history
    if path is not None:
        return UsageHistory(Path(path))
    with _history_lock:
        if _default_usage_history is None:
            _default_usage_history = UsageHistory(
                _state_dir() / "usage-history.json")
        return _default_usage_history


def _get_quota_cache(path=None):
    global _default_quota_cache
    if path is not None:
        return QuotaCache(Path(path))
    with _quota_cache_lock:
        if _default_quota_cache is None:
            _default_quota_cache = QuotaCache(
                _state_dir() / "quota-cache.json")
        return _default_quota_cache


def _quota_identity(provider, scope, raw_identity=None):
    """Return a local opaque identity without retaining its raw input."""
    stable = "default-v1" if raw_identity is None else str(raw_identity)
    material = f"{provider}\0{scope}\0{stable}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


_merge_claude_plan_usage = _split_claude._merge_claude_plan_usage


def _parse_file(path: Path, month_start: datetime, start_offset=0):
    """Parse complete usage rows from ``start_offset`` and return new offset."""
    records = []
    parsed_until = start_offset
    try:
        with open(path, "rb") as f:
            f.seek(start_offset)
            while True:
                line_start = f.tell()
                raw_line = f.readline()
                if not raw_line:
                    break
                if not raw_line.endswith(b"\n"):
                    # A writer may still be appending this JSON row. Resume at
                    # its beginning next time instead of losing the fragment.
                    parsed_until = line_start
                    break
                parsed_until = f.tell()
                try:
                    entry = json.loads(raw_line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue  # half-written last row -- the next scan takes it
                usage = (entry.get("message") or {}).get("usage")
                ts_raw = entry.get("timestamp")
                if not usage or not ts_raw:
                    continue
                try:
                    ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                except ValueError:
                    continue
                ts = ts.astimezone()  # the day boundary is the Mac's, not UTC's
                if ts < month_start:
                    continue
                tokens = (
                    (usage.get("input_tokens") or 0)
                    + (usage.get("output_tokens") or 0)
                    + (usage.get("cache_creation_input_tokens") or 0)
                    + (usage.get("cache_read_input_tokens") or 0)
                )
                if tokens <= 0:
                    continue
                msg_id = (entry.get("message") or {}).get("id")
                req_id = entry.get("requestId")
                key = f"{msg_id}:{req_id}" if msg_id and req_id else None
                day = ts.strftime("%Y-%m-%d")
                usd, unpriced = value_meter.price_usage(
                    (entry.get("message") or {}).get("model"), usage,
                    table=_price_table)
                records.append((
                    day,
                    ts.timestamp(),
                    tokens,
                    entry.get("sessionId") or str(path),
                    key,
                    usd,
                    unpriced,
                ))
    except OSError:
        pass  # removed while being read -- the next scan will see it
    return records, parsed_until


def _observe_claude_volume(store, records):
    for day, _ts, tokens, _session, _key, _usd, _unpriced in records:
        store.observe_volume("claude", day, tokens)


def _compute(projects_dir: Path, max_tracker_store=None):
    now = datetime.now().astimezone()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_key = month_start.strftime("%Y-%m")
    today = now.strftime("%Y-%m-%d")
    hour_ago = now.timestamp() - 3600

    live_paths = set()
    volume_observed = False
    for path in projects_dir.glob("**/*.jsonl"):
        try:
            st = path.stat()
        except OSError:
            continue
        # Older than the turn of the month cannot hold this month's rows
        # (rows are written forward in time): skip without opening.
        if datetime.fromtimestamp(st.st_mtime).astimezone() < month_start:
            continue
        live_paths.add(path)
        cached = _file_cache.get(path)
        stat_key = (st.st_mtime, st.st_size)
        identity = (st.st_dev, st.st_ino)
        if (cached and cached["stat"] == stat_key and
                cached.get("identity") == identity):
            continue
        can_append = (
            cached is not None and
            cached.get("month") == month_key and
            cached.get("identity") == identity and
            st.st_size > cached["stat"][1]
        )
        if can_append:
            new_records, parsed_until = _parse_file(
                path, month_start, start_offset=cached["offset"])
            cached["records"].extend(new_records)
            cached["stat"] = stat_key
            cached["offset"] = parsed_until
            if max_tracker_store is not None and new_records:
                _observe_claude_volume(max_tracker_store, new_records)
                volume_observed = True
        else:
            records, parsed_until = _parse_file(
                path, month_start, start_offset=0)
            _file_cache[path] = {
                "stat": stat_key,
                "identity": identity,
                "offset": parsed_until,
                "month": month_key,
                "records": records,
            }
            if max_tracker_store is not None and records:
                _observe_claude_volume(max_tracker_store, records)
                volume_observed = True
    for stale in set(_file_cache) - live_paths:
        del _file_cache[stale]
    if volume_observed:
        _mark_max_tracker_dirty(max_tracker_store)

    day_tokens = 0
    month_tokens = 0
    hour_tokens = 0
    month_value_usd = 0.0
    month_priced_tokens = 0
    month_unpriced_tokens = 0
    day_sessions = set()
    seen = set()
    for entry in _file_cache.values():
        for day, ts, tokens, session, key, usd, unpriced in entry["records"]:
            if key is not None:
                if key in seen:
                    continue
                seen.add(key)
            month_tokens += tokens
            month_value_usd += usd
            if unpriced:
                month_unpriced_tokens += unpriced
            else:
                month_priced_tokens += tokens
            if day == today:
                day_tokens += tokens
                day_sessions.add(session)
            if ts >= hour_ago:
                hour_tokens += tokens

    # Codex contributes to the same month total. Its rollout logs are a
    # separate tree with a separate scan; a machine without ~/.codex simply
    # returns zeros.
    codex_usd, codex_priced, codex_unpriced = codex_usage.month_value(
        now=now, table=_price_table)

    return {
        "v": 1,
        "dayTokens": day_tokens,
        "dayTokensPerHour": hour_tokens,  # the last hour = rate per hour
        "daySessions": len(day_sessions),
        "monthTokens": month_tokens,
        # The honesty invariant, API side: on a Codex-only machine there is
        # no Claude directory, and the four counters above become zeros
        # that are not measurements. The percentages already tell the
        # truth (they become null and the screen shows dashes), but the
        # counters cannot become null without older panels failing to
        # parse the payload at all
        # (tokens_parse.c: `if (!num(root, "dayTokens", &day)) goto done;`).
        # This flag says instead what the zeros mean, so no reader -- log,
        # panel or future consumer -- has to guess. Additive key, the same
        # pattern as "value" below.
        "claudeSourcePresent": projects_dir.is_dir(),
        # Additive key: tokens_parse.c:219 skips unknown top-level keys, so
        # already-flashed screens ignore it instead of failing to parse.
        "value": value_meter.build_payload(
            month_value_usd + codex_usd,
            month_unpriced_tokens + codex_unpriced,
            month_priced_tokens + codex_priced,
            claude_plan=_claude_plan, codex_plan=_codex_plan,
            plan_costs=_plan_costs, table=_price_table,
            claude_usd=month_value_usd, codex_usd=codex_usd),
        "at": now.isoformat(timespec="seconds"),
    }


# ---------------------------------------------------------------------------
# The rate-limit probe (the Clawdmeter pattern): read Claude Code's own
# OAuth token from the active Claude Desktop process or the keychain and
# make a minimal API request -- the answer is uninteresting, the HEADERS
# are the data (anthropic-ratelimit-unified-*: the session's 5 h window
# and the week window, as percent + reset time). max_tokens=0 means
# nothing is generated: the probe is effectively free. The token never
# leaves the Mac; the screen only gets percentages.

_limits_lock = threading.Lock()
_last_limits = None
_last_probed = 0.0
_limits_refreshing = False
_headers_logged = False
# Probe diagnostics, exposed on "/": where in the chain the Claude probe
# gets stuck (keychain -> HTTP -> headers -> mapping) plus the raw header
# names.
_probe_status = "not_run"
_probe_headers = []
_probe_unknown_buckets = []
_probe_cooldown_until = 0.0
_probe_failure_streak = 0
_probe_status_logged = None  # last logged status: transitions are logged, states are not
# OBS-20: why the keychain gave no token, as a content-free word ("None" =
# it gave one, or was never asked). Set on the probe thread, logged on
# change only, and carried into claudeProbe/claudeCredential on GET /.
_keychain_reason = None
# The transition log's "previous" word. A successful read is None there
# too, so a separate sentinel marks "nothing logged yet": otherwise a
# failure after a recovery would read ``start -> …`` as if the service had
# just booted, instead of ``ok -> …`` (Codex review of #111).
_KEYCHAIN_UNLOGGED = object()
_keychain_reason_logged = _KEYCHAIN_UNLOGGED
# Content-free credential readiness captured on the probe thread. GET / must
# never reread Keychain synchronously: startup health has a sub-second budget.
_claude_credential = {"status": "unknown"}
# Dead tokens (value -> reason): a candidate that got a 401/403 is NEVER
# sent again. That was the pattern behind the 429 penalty box: the
# keychain token died overnight and Desktop's frozen process token hammered
# the API every probe cycle for hours (the log for 2026-08-14 03:51-10:45
# shows six penalty rounds in a row). A refreshed token has a NEW value and
# is thereby tried again automatically; the dict is capped at 8 entries so
# it can never grow unbounded.
_dead_tokens = {}


_note_keychain_reason = _split_claude._note_keychain_reason


_read_keychain_oauth = _split_claude._read_keychain_oauth


_credentials_file_path = _split_claude._credentials_file_path


_read_credentials_file_oauth = _split_claude._read_credentials_file_oauth


_read_oauth_candidates = _split_claude._read_oauth_candidates


_oauth_credential_snapshot = _split_claude._oauth_credential_snapshot


_parse_reset_minutes = _split_claude._parse_reset_minutes


_parse_reset_at = _split_claude._parse_reset_at


_parse_limit_headers = _split_claude._parse_limit_headers


_parse_usage_limits = _split_claude._parse_usage_limits


_usage_request = _split_claude._usage_request


# Machine-wide probe lock: NO MATTER how many tokenservers happen to run
# (launchd, a worktree, a manual start on another port), at most ONE may
# talk to api.anthropic.com. Both 429 incidents of 2026-08-13/14 were at
# bottom redundant upstream traffic -- this gate makes the "one more
# instance" variant structurally harmless instead of trusting that nobody
# starts one.
_PROBE_LOCK_PATH = _state_dir() / "claude-probe.lock"

# The penalty box SURVIVES restarts: the cooldown was pure memory state, so
# every server restart forgot the backoff in progress and poked the hot
# bucket again at once (seen twice on 2026-08-14, both self-inflicted). The
# file lives next to the probe lock and is read lazily on the first probe
# cycle.
_PROBE_STATE_PATH = _state_dir() / "claude-probe-state.json"
_probe_state_loaded = False


_load_probe_state_locked = _split_claude._load_probe_state_locked


_save_probe_state = _split_claude._save_probe_state


# ---------------------------------------------------------------------------
# The OTA announcement: the latest build on the Mac, read from torget.bin's
# embedded app descriptor -- the same truth the device itself reports about
# its running version. The device compares and shows the UPDATE READY
# notice on a difference (decision 2026-08-14). Only version and build time
# are announced, never paths or content.

_OTA_BUILD_ROOT = Path(__file__).resolve().parents[2]
_ota_desc_cache = {}  # path -> (mtime, version|None)


def _read_app_desc_version(path):
    """esp_app_desc_t lives at offset 32 (image header 24 B + segment
    header 8 B): magic_word, secure_version, reserv[2], version[32],
    project[32]. Wrong magic or wrong project => None -- better silent than
    the wrong image."""
    try:
        with open(path, "rb") as handle:
            handle.seek(32)
            desc = handle.read(80)
    except OSError:
        return None
    if len(desc) < 80:
        return None
    if desc[:4] != b"\x32\x54\xcd\xab":  # ESP_APP_DESC_MAGIC_WORD, LE
        return None
    project = desc[48:80].split(b"\x00")[0].decode("utf-8", "replace")
    if project != "torget":
        return None
    version = desc[16:48].split(b"\x00")[0].decode("utf-8", "replace")
    return version or None


def _ota_available_version():
    newest = None  # (mtime, version)
    for path in _OTA_BUILD_ROOT.glob("build*/torget.bin"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        cached = _ota_desc_cache.get(str(path))
        if cached and cached[0] == mtime:
            version = cached[1]
        else:
            version = _read_app_desc_version(path)
            _ota_desc_cache[str(path)] = (mtime, version)
        if version and (newest is None or mtime > newest[0]):
            newest = (mtime, version)
    return newest[1] if newest else None


_hold_probe_lock = _split_claude._hold_probe_lock


_ProbeOutcome = _split_claude._ProbeOutcome


# Set by the publish helpers when a cycle has already recorded its streak
# and timestamp together with its outcome; _refresh_limits then leaves the
# scheduling state alone instead of writing it a second time, later, where
# GET / could see a new status beside the old streak (Codex review of #111).
_probe_cycle_published = False


_note_probe_schedule_locked = _split_claude._note_probe_schedule_locked


_publish_probe_outcome = _split_claude._publish_probe_outcome


_publish_probe_status = _split_claude._publish_probe_status


_probe_view = _split_claude._probe_view


_probe_diagnostics = _split_claude._probe_diagnostics


_probe_limits = _split_claude._probe_limits


_probe_limits_locked = _split_claude._probe_limits_locked


_probe_cycle = _split_claude._probe_cycle


_probe_interval_s = _split_claude._probe_interval_s


_refresh_limits = _split_claude._refresh_limits


_claude_oauth_probe_enabled = False


get_limits = _split_claude.get_limits


# ---------------------------------------------------------------------------
# Codex limits: PASSIVE reading -- the Codex CLI writes its rate limits
# into the rollout files (~/.codex/sessions/**/rollout-*.jsonl) every time
# it runs: used_percent, window_minutes (10080 = the week window) and
# resets_at (epoch). We read the latest snapshot; if the window has reset
# since (resets_at passed) the figure is meaningless and we serve null --
# never old percentages pretending to be fresh.

# Follows CODEX_HOME, just like the Codex CLI and the month scan: the
# desktop app and managed Windows installs set it, and run-windows-task.ps1
# exports it before the service starts. A hard-coded ~/.codex here made the
# readiness gate, the rate-limit scan, agent status and Max Tracker read a
# different profile than the month value -- on a Codex-only machine with
# its own CODEX_HOME the port never opened.
CODEX_SESSIONS = codex_usage.default_sessions_dir()
# A one-shot app-server read is sufficient; three minutes avoids frequent
# process starts without adding a supervised long-lived background process.
CODEX_LIMITS_EVERY_S = 180
CODEX_APP_SERVER_TIMEOUT_S = 15
CODEX_LIMIT_SCAN_BYTES = 1024 * 1024
CODEX_WEEK_MINUTES = 10080
_codex_limits_lock = threading.Lock()
_last_codex_limits = None


def _any_provider_dir(projects_dir):
    """True when at least one of the providers' directories exists.

    Startup waits on this instead of on Claude alone: either provider is
    enough for the service to have something to serve.
    """
    return projects_dir.is_dir() or CODEX_SESSIONS.is_dir()


_last_codex_read = 0.0
_codex_refreshing = False


# Moved to codex_rollout.py (a leaf module max_tracker.py's backfill can
# import too, without the two modules ever importing each other): the
# envelope-acceptance rule and timestamp parsing are re-exported here under
# their original private names so every existing call site is unchanged.
_codex_rollout_rate_limits = codex_rollout_rate_limits
_observation_timestamp = observation_timestamp


if __package__:
    from . import codex_quota as _split_codex
else:
    import codex_quota as _split_codex

_codex_window = _split_codex._codex_window


_codex_general_observation = _split_codex._codex_general_observation


_codex_session_observation = _split_codex._codex_session_observation


_camel_codex_window = _split_codex._camel_codex_window


_parse_codex_rate_limits_response = _split_codex._parse_codex_rate_limits_response


_codex_app_server_command = _split_codex._codex_app_server_command


_pump_lines = _split_codex._pump_lines


_read_codex_app_server_limits = _split_codex._read_codex_app_server_limits


_read_latest_rate_limits = _split_codex._read_latest_rate_limits


_read_codex_observations = _split_codex._read_codex_observations


_scan_codex_limits = _split_codex._scan_codex_limits


_refresh_codex_limits = _split_codex._refresh_codex_limits


_read_codex_limits = _split_codex._read_codex_limits


if __package__:
    from . import snapshot as _split_snapshot
else:
    import snapshot as _split_snapshot

_reset_at = _split_snapshot._reset_at


_reset_minutes = _split_snapshot._reset_minutes


_quota_record_key = _split_snapshot._quota_record_key


_quota_cache_writer = _split_snapshot._quota_cache_writer


_persist_quota_records_async = _split_snapshot._persist_quota_records_async


# MaxTrackerStore.save() rewrites every provider-day it knows about (the
# quota cache above persists one small record at a time instead), so the
# analogous "atomic save" trigger here is a dirty flag drained by a single
# background writer -- mirroring _persist_quota_records_async's shape
# (queue off the calling thread, coalesce a burst into one trailing write)
# without a per-record dedup this store has no notion of.
_max_tracker_writer_lock = threading.Lock()
_max_tracker_dirty = False
_max_tracker_writer_running = False
_ERROR_LOG_THROTTLE_S = 300.0  # persistent error: one log line per 5 min is enough
_max_tracker_save_failing_since = None  # monotonic; None = saving fine
_last_save_error_logged = None  # None = never logged (0.0 swallows the first
                                # error on a freshly started machine --
                                # monotonic counts from boot)


_max_tracker_writer = _split_snapshot._max_tracker_writer


_mark_max_tracker_dirty = _split_snapshot._mark_max_tracker_dirty


_valid_window_minutes = _split_snapshot._valid_window_minutes


# OBS-39 evidence: a live reading that is LOWER than the cached one for the
# same, unexpired reset. Usage only accumulates within a window, so either
# the live source lags or the API re-baselined the window -- which of the
# two decides whether the cache may become an arbitration participant
# against the probe. Logged once per (provider, scope, reset) and listed
# on GET / so the comb routine can count them; the live reading still
# wins, as before.
_quota_regressions = {}
_quota_regressions_lock = threading.Lock()


_note_quota_regression = _split_snapshot._note_quota_regression


_quota_regressions_view = _split_snapshot._quota_regressions_view


_resolve_weekly_quota = _split_snapshot._resolve_weekly_quota


_add_forecast = _split_snapshot._add_forecast


_refresh_usage_totals = _split_snapshot._refresh_usage_totals


_usage_totals_state_locked = _split_snapshot._usage_totals_state_locked


_usage_totals_state = _split_snapshot._usage_totals_state


usage_totals_are_placeholders = _split_snapshot.usage_totals_are_placeholders


_startup_totals_placeholder = _split_snapshot._startup_totals_placeholder


_start_usage_refresh = _split_snapshot._start_usage_refresh


get_snapshot = _split_snapshot.get_snapshot


if __package__:
    from . import http_server as _split_http
else:
    import http_server as _split_http

BoundedThreadingHTTPServer = _split_http.BoundedThreadingHTTPServer


Handler = _split_http.Handler


def _ipv4_address(value):
    try:
        return str(ipaddress.IPv4Address(value))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected an IPv4 address") from exc


def _codex_interval(value):
    try:
        seconds = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected seconds between 120 and 300") from exc
    if not 120 <= seconds <= 300:
        raise argparse.ArgumentTypeError("expected seconds between 120 and 300")
    return seconds


class _TokenserverParser(argparse.ArgumentParser):
    def parse_known_args(self, args=None, namespace=None):
        parsed, remaining = super().parse_known_args(args, namespace)
        if parsed.allow_panel is None:
            panel = os.environ.get("VIBEPULSE_PANEL_IP")
            try:
                parsed.allow_panel = [_ipv4_address(panel)] if panel else []
            except argparse.ArgumentTypeError as exc:
                self.error(f"VIBEPULSE_PANEL_IP: {exc}")
        return parsed, remaining


def _build_arg_parser():
    ap = _TokenserverParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8737)
    ap.add_argument("--bind", type=_ipv4_address, default="127.0.0.1",
                    help="IPv4 address to bind (default: loopback)")
    ap.add_argument("--allow-panel", type=_ipv4_address, action="append", default=None,
                    help="allowed panel IPv4 address; repeat for multiple panels")
    ap.add_argument("--claude-oauth-probe", action="store_true",
                    help="opt in to the read-only Claude OAuth usage probe")
    ap.add_argument("--codex-limits-interval", type=_codex_interval, default=180,
                    help="Codex quota polling interval in seconds (120–300)")
    ap.add_argument("--dir", default=os.path.expanduser("~/.claude/projects"))
    ap.add_argument(
        "--claude-plan", choices=["pro", "max5x", "max20x"], default=None,
        help="the Claude plan for Max Tracker's badge (optional, "
             "allowlisted in max_tracker.PLAN_LABELS)")
    ap.add_argument(
        "--plan", action="append", metavar="PROVIDER=USD", default=[],
        help="what a subscription actually costs per month, in USD: "
             "--plan claude=200 --plan codex=20. Repeatable, one per "
             "provider, no allowlist of plan names. USD because the API list "
             "prices it is compared against are USD -- convert once if you "
             "pay in something else. Without it the provider's public list "
             "price is used and the payload marks the figure as a default")
    ap.add_argument(
        "--plan-cost-usd", type=float, default=None,
        help="deprecated alias for --plan claude=USD")
    ap.add_argument(
        "--prices", default=None,
        help="path to a JSON file merged over tools/tokenserver/prices.json "
             "(which is generated by update_prices.py). State only what "
             "differs: a corrected rate, or a model the catalogue does not "
             "carry yet. No code change needed")
    ap.add_argument(
        "--codex-plan", choices=["plus", "pro"], default=None,
        help="the Codex plan for Max Tracker's badge (optional, "
             "allowlisted in max_tracker.PLAN_LABELS)")
    ap.add_argument(
        "--github-repo", type=normalize_repo,
        default=os.environ.get("VIBEPULSE_GITHUB_REPO") or None,
        help="optional public GitHub repo as owner/repository. "
             "Can also be set with VIBEPULSE_GITHUB_REPO.")
    ap.add_argument(
        "--grok", action="store_true",
        default=os.environ.get("VIBEPULSE_GROK") == "1",
        help="optional local Grok source; never published to relays")
    ap.add_argument(
        "--grok-source", choices=["auto", "subscription", "xai", "openrouter", "manual", "bots"],
        default=os.environ.get("VIBEPULSE_GROK_SOURCE", "auto"),
        help="Grok source (requires --grok)")
    ap.add_argument(
        "--lovable", action="store_true",
        default=os.environ.get("VIBEPULSE_LOVABLE") == "1",
        help="optional read-only Lovable plan + credit balance on"
             " /api/lovable. Choose MCP, the local Chrome bridge, or both"
             " with --lovable-source."
             " Can also be set with VIBEPULSE_LOVABLE=1. Never published to"
             " a relay")
    ap.add_argument(
        "--lovable-source", choices=["auto", "browser", "mcp"],
        default=os.environ.get("VIBEPULSE_LOVABLE_SOURCE", "auto"),
        help="Lovable source (requires --lovable): auto combines both; browser"
             " needs no MCP OAuth login; mcp uses only official get_workspace")
    ap.add_argument(
        "--publish", metavar="RELAY_URL", default=None,
        help="also POST the numbers endpoints (/api/tokens, /api/max-tracker,"
             " /api/github) to a relay mailbox on the internet, so a panel"
             " that cannot reach this LAN still gets them (docs/relay.md)."
             " The URL is the mailbox address INCLUDING its secret path."
             " Agent status and Needs You are never published -- the relay"
             " carries numbers, not activity")
    ap.add_argument(
        "--publish-name", default=None,
        help="publisher name sent with every relay POST (default: this"
             " machine's hostname). Several machines may publish to the same"
             " mailbox; the mailbox merges freshest-per-source by name")
    claude_interactions = ap.add_mutually_exclusive_group()
    claude_interactions.add_argument(
        "--interactions", action="store_true",
        help="deprecated alias for --claude-interactions; accept Claude Code "
             "hooks on loopback and let a paired device "
             "answer them ('Needs You'). Enables Claude only and saves that "
             "choice. Needs a device key "
             "(VIBEPULSE_DEVICE_KEY, ~/.vibepulse-device-key, or "
             "TK_VIBEPULSE_DEVICE_KEY in secrets.h) before the device can "
             "answer anything")
    claude_interactions.add_argument(
        "--claude-interactions", action=argparse.BooleanOptionalAction,
        default=None,
        help="enable or disable Claude Code interaction hooks on loopback; "
             "the explicit choice is saved (use --no-claude-interactions "
             "to disable a saved opt-in)")
    ap.add_argument(
        "--codex-interactions", action=argparse.BooleanOptionalAction,
        default=None,
        help="enable or disable Codex question and permission interactions "
             "on loopback; the explicit choice is saved")
    ap.add_argument(
        "--interaction-detail", action=argparse.BooleanOptionalAction,
        default=None,
        help="enable or disable sending question text and commands to the "
             "panel; the explicit choice is saved. Enabling is a "
             "DELIBERATE widening of the privacy contract — without it the "
             "screen learns only that something is waiting, and in which "
             "project, and can only deny or defer to the terminal")
    ap.add_argument(
        "--legacy-claude-panel-v1", action=argparse.BooleanOptionalAction,
        default=None,
        help="enable or disable the saved INSECURE compatibility protocol "
             "for old Claude-only panel firmware. Default off. Current "
             "Claude and all Codex interactions remain provider/digest-bound")
    interaction_relay = ap.add_mutually_exclusive_group()
    interaction_relay.add_argument(
        "--interaction-relay", metavar="HTTPS_ORIGIN", default=None,
        help="enable the saved end-to-end encrypted Needs You relay at this "
             "HTTPS origin. Requires a provider, --interaction-detail, the "
             "paired device key, mailbox, private Mac token, and optional "
             "relay dependency; a missing requirement disables only this "
             "adapter")
    interaction_relay.add_argument(
        "--no-interaction-relay", action="store_const", const=False,
        dest="interaction_relay",
        help="disable the saved encrypted interaction relay without "
             "removing its URL, mailbox, providers, or other features")
    ap.add_argument(
        "--agent-status-relay", action=argparse.BooleanOptionalAction,
        default=None,
        help="enable or disable the independently saved end-to-end encrypted "
             "Claude/Codex live-status relay. Default off; Cloudflare sees "
             "only fixed-size ciphertext and timing")
    ap.add_argument(
        "--interaction-timeout", type=float, default=120.0,
        help="seconds to hold a hook open before handing the decision back "
             "to the terminal (default 120). Keep it below the timeout in "
             "the hook's own settings entry, so we answer before Claude "
             "Code stops listening")
    return ap


def _resolve_interaction_config(args, path=None):
    """Atomically merge explicit CLI choices into the saved switches.

    Explicit choices are persisted before later server startup (and therefore
    remain saved even if that process subsequently cannot bind its port).
    """
    config_path = (Path(path) if path is not None else
                   _state_dir() / "config.json")
    with config_lock(config_path):
        invalid_saved = False
        try:
            saved = load_config(config_path)
        except ConfigError:
            log.error("invalid VibePulse configuration in %s — saved "
                      "interactions are turned off", config_path,
                      exc_info=True)
            saved = VibePulseConfig()
            invalid_saved = True
        claude_override = (True if args.interactions else
                           args.claude_interactions)

        def chosen(saved_value, override):
            return saved_value if override is None else override

        resolved = VibePulseConfig(
            claude_interactions=chosen(
                saved.claude_interactions, claude_override),
            codex_interactions=chosen(
                saved.codex_interactions, args.codex_interactions),
            interaction_detail=chosen(
                saved.interaction_detail, args.interaction_detail),
            legacy_claude_panel_v1=chosen(
                saved.legacy_claude_panel_v1,
                args.legacy_claude_panel_v1),
            interaction_relay=chosen(
                saved.interaction_relay,
                (True if isinstance(args.interaction_relay, str)
                 else args.interaction_relay)),
            agent_status_relay=chosen(
                saved.agent_status_relay, args.agent_status_relay),
            interaction_relay_url=(
                args.interaction_relay
                if isinstance(args.interaction_relay, str)
                else saved.interaction_relay_url),
            interaction_mailbox=saved.interaction_mailbox,
        )
        explicit = (claude_override is not None or
                    args.codex_interactions is not None or
                    args.interaction_detail is not None or
                    args.legacy_claude_panel_v1 is not None or
                    args.interaction_relay is not None or
                    args.agent_status_relay is not None)
        if explicit:
            # An explicit valid choice may repair a bad saved file. Keeping
            # this save under the same lock as the read prevents lost merges.
            save_config(config_path, resolved)
        elif invalid_saved:
            return VibePulseConfig()
        return resolved


def _configure_interactions(config, interaction_timeout, audit=None):
    """Install the resolved provider switches and their one shared store."""
    Handler.claude_interactions = config.claude_interactions
    Handler.codex_interactions = config.codex_interactions
    Handler.interaction_detail = config.interaction_detail
    Handler.legacy_claude_panel_v1 = config.legacy_claude_panel_v1
    Handler.interaction_store = None
    Handler.interaction_timeout_s = max(5.0, interaction_timeout)
    if not (config.claude_interactions or config.codex_interactions):
        return None
    secret = interactions.read_device_key()
    Handler.interaction_store = InteractionStore(
        secret=secret or "", reveal_detail=config.interaction_detail,
        audit=audit)
    return secret


def _read_interaction_mac_token(path=None, environ=None):
    """Read one private Mac-role bearer without ever logging its value."""
    def valid(value):
        if not isinstance(value, str) or \
                re.fullmatch(r"[A-Za-z0-9_-]{43}", value) is None:
            return False
        try:
            decoded = base64.b64decode(
                value + "=", altchars=b"-_", validate=True)
        except (TypeError, ValueError):
            return False
        return (len(decoded) == 32 and
                base64.urlsafe_b64encode(decoded).rstrip(b"=").decode(
                    "ascii") == value)

    environ = os.environ if environ is None else environ
    value = environ.get("VIBEPULSE_INTERACTION_MAC_TOKEN")
    if valid(value):
        return value
    if value is not None:
        return None

    token_path = (Path.home() / ".vibepulse-interaction-relay-token"
                  if path is None else Path(path))
    fd = None
    try:
        before = os.lstat(token_path)
        if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
            return None
        if os.name == "posix" and stat.S_IMODE(before.st_mode) != 0o600:
            return None
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | \
            getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(token_path, flags)
        descriptor = os.fstat(fd)
        after = os.lstat(token_path)
        if not stat.S_ISREG(descriptor.st_mode) or \
                stat.S_ISLNK(after.st_mode) or \
                not os.path.samestat(before, descriptor) or \
                not os.path.samestat(descriptor, after) or \
                (os.name == "posix" and
                 stat.S_IMODE(descriptor.st_mode) != 0o600):
            return None
        raw = os.read(fd, 257)
        if len(raw) > 256:
            return None
        try:
            text = raw.decode("ascii", "strict")
        except UnicodeError:
            return None
        if text.endswith("\n"):
            text = text[:-1]
        if not valid(text):
            return None
        return text
    except (FileNotFoundError, OSError):
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _configure_interaction_relay(config, secret, *, environ=None,
                                 relay_factory=None, audit=None):
    """Start either encrypted relay without coupling their opt-in rules."""
    Handler.interaction_relay_status = "off"
    Handler.interaction_relay_reason = None
    Handler.agent_status_relay_status = "off"
    Handler.agent_status_relay_reason = None
    want_interactions = config.interaction_relay
    want_status = config.agent_status_relay
    if not (want_interactions or want_status):
        return None

    def disable_interactions(reason):
        Handler.interaction_relay_status = "disabled"
        Handler.interaction_relay_reason = reason
    def disable_status(reason):
        Handler.agent_status_relay_status = "disabled"
        Handler.agent_status_relay_reason = reason

    publish_interactions = want_interactions
    publish_status = want_status
    if publish_interactions and (
            not (config.claude_interactions or config.codex_interactions) or
            Handler.interaction_store is None):
        disable_interactions("provider-required")
        publish_interactions = False
    if publish_interactions and not config.interaction_detail:
        disable_interactions("detail-required")
        publish_interactions = False
    status_source = getattr(Handler.agent_status, "snapshot", None)
    if publish_status and not callable(status_source):
        disable_status("status-source-missing")
        publish_status = False
    if not (publish_interactions or publish_status):
        return None

    def disable_shared(reason):
        if publish_interactions:
            disable_interactions(reason)
        if publish_status:
            disable_status(reason)
        return None

    if not isinstance(secret, str) or \
            re.fullmatch(r"[0-9A-Fa-f]{64}", secret) is None:
        return disable_shared("device-key-missing")
    if config.interaction_relay_url is None:
        return disable_shared("url-missing")
    if config.interaction_mailbox is None:
        return disable_shared("mailbox-missing")
    mac_token = _read_interaction_mac_token(environ=environ)
    if mac_token is None:
        return disable_shared("mac-token-missing")

    adapter = None
    try:
        if relay_factory is None:
            if __package__:
                from .interaction_relay import InteractionRelay
            else:  # direct execution
                from interaction_relay import InteractionRelay
            relay_factory = InteractionRelay
        adapter = relay_factory(
            store=(Handler.interaction_store
                   if publish_interactions else None),
            publish_interactions=publish_interactions,
            publish_agent_status=publish_status,
            status_source=(status_source if publish_status else None),
            base_url=config.interaction_relay_url,
            mailbox=config.interaction_mailbox,
            mac_token=mac_token,
            device_key_hex=secret,
            audit=audit,
        )
        adapter.start()
    except ImportError:
        return disable_shared("crypto-unavailable")
    except Exception:
        if adapter is not None:
            try:
                adapter.stop()
            except Exception:  # noqa: S110 - best-effort teardown on the failure path
                pass
        return disable_shared("configuration-invalid")
    if publish_interactions:
        Handler.interaction_relay_status = "ready"
        Handler.interaction_relay_reason = None
    if publish_status:
        Handler.agent_status_relay_status = "ready"
        Handler.agent_status_relay_reason = None
    return adapter


def _run_max_tracker_backfill(store, stop_event):
    """Drain MaxTrackerStore.backfill_step() on the same 0.5 s cadence as
    agent_status.POLL_S, forever -- never permanently stopping.

    Design choice, made explicit per Task 6: backfill_step()'s idle path
    (both roots fully drained) only globs each root and stats already-known
    files -- see MaxTrackerStore._advance_one_file, which returns without
    opening anything once every discovered inode is marked done. That is
    cheap enough to call every tick indefinitely, so this loop never
    switches itself off; it just keeps discovering newly-appeared rollout/
    session files on its own, without needing a restart.
    """
    # None = never logged. Not 0.0: time.monotonic() counts from boot, so
    # on a machine up for less than the throttle window "now - 0.0" is
    # below it and the FIRST failure would be swallowed -- the same trap
    # _last_compute_error_logged already documents (CI's fresh VM).
    last_error_logged = None
    while not stop_event.is_set():
        try:
            if store.backfill_step():
                _mark_max_tracker_dirty(store)
        except Exception as exc:
            # The loop must survive a bad file (OBS-08's lesson: a crashed
            # recompute must not freeze the numbers), but not silently:
            # the first failure logs at once, then one line per ten
            # minutes names the failure class.
            now = time.monotonic()
            if last_error_logged is None or now - last_error_logged >= 600:
                last_error_logged = now
                log.warning("max-tracker backfill step failed: %s: %s",
                            type(exc).__name__, exc)
        if stop_event.wait(MAX_TRACKER_BACKFILL_TICK_S):
            break


def _read_github_token():
    """A read-only GitHub token for the stargazer read, from env or a
    git-ignored file. Never committed; only ever sent to api.github.com.

    Order: ``GITHUB_TOKEN``/``TG_GITHUB_TOKEN`` env, then ``~/.torget-github-token``
    (stable across worktrees), then ``<repo>/.github-token``. A dedicated
    fine-grained token scoped to public repositories, read-only, is enough --
    GitHub only requires the request to be *authenticated*, not privileged.
    """
    for name in ("GITHUB_TOKEN", "TG_GITHUB_TOKEN"):
        value = os.environ.get(name)
        if value and value.strip():
            return value.strip()
    repo_root = Path(__file__).resolve().parents[2]
    for path in (Path.home() / ".torget-github-token",
                 repo_root / ".github-token"):
        try:
            token = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if token:
            return token
    # secrets.h -- the git-ignored C secret store, home of TG_OTA_TOKEN.
    # Parsed the same way tools/ota-flash.sh reads its token:
    #   #define TG_GITHUB_TOKEN "github_pat_..."
    try:
        header = (repo_root / "secrets.h").read_text(
            encoding="utf-8", errors="ignore")
        match = re.search(
            r'#\s*define\s+TG_GITHUB_TOKEN\s+"([^"]+)"', header)
        if match and match.group(1).strip():
            return match.group(1).strip()
    except OSError:
        pass
    return None


def main():
    ap = _build_arg_parser()
    args = ap.parse_args()
    global _claude_oauth_probe_enabled, CODEX_LIMITS_EVERY_S
    _claude_oauth_probe_enabled = args.claude_oauth_probe
    CODEX_LIMITS_EVERY_S = args.codex_limits_interval

    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    _maybe_rotate_own_log()
    threading.Thread(
        target=_run_log_rotation_watch,
        args=(threading.Event(),),
        name="log-rotation-watch",
        daemon=True,
    ).start()
    log.info("starting: rev %s", _SERVER_REV)
    global _claude_plan, _codex_plan, _plan_costs, _price_table
    _claude_plan = args.claude_plan
    _codex_plan = args.codex_plan
    _plan_costs = value_meter.parse_plan_costs(
        args.plan, legacy_claude=args.plan_cost_usd)
    # A bad --prices file is a hard startup failure, never a silent fallback:
    # pricing against rates the operator believes they replaced is exactly the
    # failure the value multiple exists to avoid.
    _price_table = value_meter.load_prices(args.prices)
    interaction_config = _resolve_interaction_config(args)

    github_monitor = None
    if args.github_repo:
        github_token = _read_github_token()
        github_monitor = GitHubMonitor(args.github_repo, token=github_token)
        github_monitor.start()
        log.info("GitHub monitor started for the public repo %s "
                 "(stargazers: %s)", args.github_repo,
                 "auth" if github_token else "anonymous — the name becomes "
                 "'someone'")
    Handler.github_monitor = github_monitor

    grok_monitor = GrokMonitor(args.grok_source) if args.grok else None
    if grok_monitor is not None:
        grok_monitor.start()
    Handler.grok_monitor = grok_monitor

    lovable_monitor = None
    if args.lovable:
        lovable_monitor = LovableMonitor()
        if args.lovable_source != "browser":
            lovable_monitor.start()
        log.info("Lovable enabled (source: %s; credentials stay on this computer)",
                 args.lovable_source)
    Handler.lovable_monitor = lovable_monitor
    Handler.lovable_browser = (LovableBrowserBridge()
                              if args.lovable and args.lovable_source != "mcp"
                              else None)

    Handler.projects_dir = Path(args.dir)
    if not _any_provider_dir(Handler.projects_dir):
        # Was: SystemExit. Under launchd (KeepAlive without
        # ThrottleInterval) that became a silent respawn every ~10 s that
        # filled the log. Wait instead -- the directory appears once the
        # agent has run a first time on the machine.
        #
        # Wait for EITHER provider, not just Claude. The Codex figures are
        # read from CODEX_SESSIONS and do not need projects_dir at all, so
        # a Codex-only machine has everything it needs -- had we waited for
        # Claude there, the port would never open, nothing would be
        # advertised over DNS-SD, and the panel would find a computer it
        # cannot ask. The README's prerequisite is "Claude Code and/or
        # Codex"; either is enough.
        log.warning("found neither %s nor %s — is Claude Code or Codex on "
                    "this machine? Waiting for one of them to appear "
                    "(Ctrl-C aborts).",
                    Handler.projects_dir, CODEX_SESSIONS)
        try:
            while not _any_provider_dir(Handler.projects_dir):
                time.sleep(30)
        except KeyboardInterrupt:
            raise SystemExit(1) from None
        log.info("found a provider directory — continuing startup.")
    if not Handler.projects_dir.is_dir():
        # Starts anyway: Path.glob on a directory that does not exist gives
        # an empty result without raising, so the Claude figures become
        # zero instead of an error. Codex-only is a fully valid state, not
        # a half-broken one.
        log.info("%s missing — continuing without Claude figures (Codex "
                 "found).",
                 Handler.projects_dir)

    # The first scan is a warm-up plus a log line -- /api/tokens redoes
    # get_snapshot per request anyway, and the HTTP threads already run it
    # in parallel, so the same call tolerates a background thread. It used
    # to sit BEFORE bind, which with large log directories kept the port
    # closed for minutes after every `launchctl kickstart`. That was always
    # sad for the screen; with Needs You it became actually wrong -- a hook
    # that gets connection refused falls back (entirely safely, but
    # entirely needlessly) to the terminal although the service is seconds
    # from being able to hold it. Now the server binds at once and warms
    # up in the background: agent status and the hooks are incremental and
    # answer meaningfully right away, /api/tokens answers once the scan is
    # done (the screen shows dashes/stale until then, just as on a network
    # error).
    def _first_scan_warmup():
        global _snapshot_refreshing
        t0 = time.monotonic()
        # Do the scan itself here, on this thread, instead of going via
        # get_snapshot: that now answers at once with a placeholder (issue
        # #62) and starts the scan in the background, and a log line built
        # on the placeholder would have said "0 tokens today". The claim is
        # made under the lock so an early /api/tokens and the warm-up never
        # run _compute at the same time; if we lose the race we wait for
        # that thread's result instead.
        with _cache_lock:
            claimed = _last_result is None and not _snapshot_refreshing
            if claimed:
                _snapshot_refreshing = True
        if claimed:
            _refresh_usage_totals(Handler.projects_dir)
        else:
            while (_last_result is None and
                   time.monotonic() - t0 < FIRST_SCAN_WAIT_S):
                time.sleep(0.2)
        snap = _last_result
        if snap is None:
            # _refresh_usage_totals has already logged the crash (throttled)
            # and usageTotals on GET / stays on refreshing until the next
            # attempt.
            log.warning("the first scan produced no result in %.0f s — "
                        "/api/tokens serves placeholders until a recompute "
                        "succeeds", time.monotonic() - t0)
            return
        # The same honesty as net.c and the simulator: without a Claude
        # source the zeros are not measurements, and "0 tokens today" in
        # the startup event reads as a day without work to whoever combs
        # the logs.
        if not snap.get("claudeSourcePresent", True):
            log.info("first scan %.1f s: no Claude source on this machine "
                     "— volume unknown, not zero",
                     time.monotonic() - t0)
            return
        log.info("first scan %.1f s: %s tokens today, %d sessions, "
                 "%s this month",
                 time.monotonic() - t0,
                 f"{snap['dayTokens']:,}".replace(",", " "),
                 snap["daySessions"],
                 f"{snap['monthTokens']:,}".replace(",", " "))

    threading.Thread(target=_first_scan_warmup, name="first-scan-warmup",
                     daemon=True).start()

    status_service = AgentStatusService(
        projects_dir=Handler.projects_dir,
        codex_sessions=CODEX_SESSIONS,
    )
    status_service.poll_once()
    status_service.start()
    Handler.agent_status = status_service

    max_tracker_store = MaxTrackerStore(
        _state_dir() / "max-tracker.json",
        CODEX_SESSIONS, Handler.projects_dir)
    Handler.max_tracker_store = max_tracker_store
    Handler.plans = {"claude": args.claude_plan, "codex": args.codex_plan}

    secret = _configure_interactions(
        interaction_config, args.interaction_timeout,
        audit=lambda action, row: log.info(
            "interaction %s: %s", action,
            json.dumps(row, sort_keys=True)))
    if secret is None and interaction_config.agent_status_relay:
        secret = interactions.read_device_key()
    if interaction_config.legacy_claude_panel_v1:
        log.warning("UNSAFE COMPATIBILITY ON: the old Claude panel's v1 "
                    "answers lack the provider/digest binding. Turn it off "
                    "with --no-legacy-claude-panel-v1 once old firmware is "
                    "no longer in use. Codex stays v2.")
    if Handler.interaction_store is not None:
        log.info("Needs You on: Claude=%s, Codex=%s on 127.0.0.1:%d, "
                 "holding %.0f s. "
                 "Device key: %s. Content to the screen: %s",
                 "yes" if interaction_config.claude_interactions else "no",
                 "yes" if interaction_config.codex_interactions else "no",
                 args.port, Handler.interaction_timeout_s,
                 "present" if secret else "MISSING — the device cannot answer",
                 "yes (--interaction-detail)"
                 if interaction_config.interaction_detail
                 else "no, only that something is waiting")
        if not secret:
            log.warning("no device key found — hooks are parked and fall "
                        "back to the terminal. Set TK_VIBEPULSE_DEVICE_KEY "
                        "in secrets.h (the same value the screen is built "
                        "with) to be able to answer.")

    interaction_relay_adapter = _configure_interaction_relay(
        interaction_config,
        secret,
        audit=lambda action, row: log.info(
            "encrypted interaction relay %s: %s", action,
            json.dumps(row, sort_keys=True)),
    )
    if Handler.interaction_relay_status == "ready":
        log.info("encrypted Needs You relay ready (E2E; no questions or "
                 "commands are logged)")
    elif Handler.interaction_relay_status == "disabled":
        log.warning("encrypted Needs You relay off: %s; LAN and the "
                    "terminal fallback continue",
                    Handler.interaction_relay_reason)
    if Handler.agent_status_relay_status == "ready":
        log.info("encrypted agent-status relay ready (E2E; fixed size, "
                 "short lifetime, no plaintext at the cloud)")
    elif Handler.agent_status_relay_status == "disabled":
        log.warning("encrypted agent-status relay off: %s; direct LAN "
                    "continues", Handler.agent_status_relay_reason)

    relay_publisher = None
    if args.publish:
        # The producers ARE the handler's: the relay can never drift from
        # what the LAN endpoints serve. Agent status and Needs You are
        # deliberately not published -- the relay carries figures, never
        # activity (the same boundary the firmware's
        # test/test_relay_boundary.py holds).
        def _tokens_payload():
            return get_snapshot(Handler.projects_dir,
                                max_tracker_store=Handler.max_tracker_store)

        def _tracker_payload():
            quota_snapshot = get_snapshot(
                Handler.projects_dir,
                max_tracker_store=Handler.max_tracker_store)
            today = datetime.now().astimezone().date().isoformat()
            payload = Handler.max_tracker_store.snapshot(today, Handler.plans)
            payload["stale"] = bool(
                quota_snapshot.get("claudeWeekStale") or
                quota_snapshot.get("codexWeekStale"))
            return payload

        def _github_payload():
            return (github_monitor.snapshot() if github_monitor is not None
                    else disabled_snapshot())

        machine = args.publish_name or socket.gethostname().split(".")[0]
        relay_publisher = Publisher(args.publish, machine, {
            "/api/tokens": _tokens_payload,
            "/api/max-tracker": _tracker_payload,
            "/api/github": _github_payload,
        })
        relay_publisher.start()
        log.info("publishing figures to the relay as \"%s\" (at most every "
                 "5 min for quotas and every 30 min for GitHub/Max Tracker; "
                 "agent status and Needs You are NEVER published)",
                 machine)

    backfill_stop = threading.Event()
    backfill_thread = threading.Thread(
        target=_run_max_tracker_backfill,
        args=(max_tracker_store, backfill_stop),
        name="max-tracker-backfill",
        daemon=True,
    )
    backfill_thread.start()

    srv = None
    discovery = DiscoveryAdvertiser(log)
    try:
        srv = BoundedThreadingHTTPServer((args.bind, args.port), Handler,
                                         allowed_ips=args.allow_panel)
        if not ipaddress.ip_address(args.bind).is_loopback:
            discovery.start(args.port)
        Handler.discovery_status = discovery.status
        Handler.discovery_reason = discovery.reason
        log.info("serving http://%s:%d/api/tokens, "
                 "/api/agent-status, /api/max-tracker and /api/github "
                 "(LAN — do not expose it outward)", args.bind, args.port)
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        discovery.stop()
        if interaction_relay_adapter is not None:
            interaction_relay_adapter.stop()
        if relay_publisher is not None:
            relay_publisher.stop()
        if github_monitor is not None:
            github_monitor.stop()
        if grok_monitor is not None:
            grok_monitor.stop()
        if lovable_monitor is not None:
            lovable_monitor.stop()
        backfill_stop.set()
        backfill_thread.join(timeout=max(1.0, MAX_TRACKER_BACKFILL_TICK_S * 4))
        try:
            max_tracker_store.save()  # final flush, the same as the stop() flow
        except Exception:
            log.exception("max-tracker: final flush failed — today's peaks "
                          "may be missing after a restart")
        status_service.stop()
        if srv is not None:
            srv.server_close()


if __name__ == "__main__":
    main()
