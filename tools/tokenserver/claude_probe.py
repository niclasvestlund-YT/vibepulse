"""Extracted tokenserver implementation; shared state remains on the service module."""

import sys

ts = (sys.modules[f"{__package__}.tokenserver"] if __package__
      else sys.modules.get("tokenserver", sys.modules["__main__"]))

def _claude_plan_usage_path():
    """Claude Desktop's local, content-free plan history.

    The file is owned and updated by the official client. It contains only
    time, organization and percentages for the five-hour/week window -- no
    prompts, answers, commands or OAuth secrets.
    """
    if ts._IS_WINDOWS:
        app_data = ts.os.environ.get('APPDATA')
        base = ts.Path(app_data) if app_data else ts.Path.home() / 'AppData' / 'Roaming'
        return base / 'Claude' / 'plan-usage-history.json'
    return ts.Path.home() / 'Library' / 'Application Support' / 'Claude' / 'plan-usage-history.json'


def _read_claude_plan_usage(path=None, now_ts=None):
    """Return the latest strict, fresh local usage sample, or ``None``.

    This is a passive fallback for when the access token the tokenserver can
    read has expired while Claude Desktop still has a current usage picture.
    The whole file is size-capped and the latest entry is validated
    fail-closed; the raw organization id never leaves the function.
    """
    usage_path = ts._claude_plan_usage_path() if path is None else ts.Path(path)
    current_ts = ts.time.time() if now_ts is None else now_ts
    try:
        size = usage_path.stat().st_size
        if size <= 0 or size > ts.CLAUDE_PLAN_USAGE_MAX_BYTES:
            ts._claude_plan_usage_status = 'invalid_size'
            return None
        payload = ts.json.loads(usage_path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        ts._claude_plan_usage_status = 'missing'
        return None
    except (OSError, UnicodeError, ts.json.JSONDecodeError):
        ts._claude_plan_usage_status = 'invalid'
        return None
    if not isinstance(payload, dict) or payload.get('version') != 2 or (not isinstance(payload.get('samples'), list)) or (not payload['samples']):
        ts._claude_plan_usage_status = 'unsupported'
        return None
    samples = payload['samples']
    latest = samples[-1]
    if not isinstance(latest, dict):
        ts._claude_plan_usage_status = 'invalid'
        return None
    timestamp_ms = latest.get('t')
    org = latest.get('org')
    usage = latest.get('u')
    if not isinstance(timestamp_ms, int) or isinstance(timestamp_ms, bool) or timestamp_ms <= 0 or (not isinstance(org, str)) or (not 1 <= len(org.encode('utf-8')) <= 128) or (not isinstance(usage, dict)):
        ts._claude_plan_usage_status = 'invalid'
        return None
    values = []
    for key in ('fh', 'sd'):
        value = usage.get(key)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or (not ts.math.isfinite(value)) or (not 0 <= value <= 100):
            ts._claude_plan_usage_status = 'invalid'
            return None
        values.append(round(float(value), 1))
    observed_at = timestamp_ms / 1000
    age_s = current_ts - observed_at
    if age_s < -60 or age_s > ts.CLAUDE_PLAN_USAGE_FRESH_S:
        ts._claude_plan_usage_status = 'stale'
        return None
    ts._claude_plan_usage_status = 'fresh'
    return {'session_pct': values[0], 'week_pct': values[1], 'observed_at': int(observed_at)}


def _claude_statusline_path():
    if ts._claude_statusline_path_override is not None:
        return ts.Path(ts._claude_statusline_path_override)
    return ts._state_dir() / ts.statusline_bridge.SAMPLE_NAME


def _read_claude_statusline(path=None, now_ts=None):
    """The bridge's validated windows, or ``None`` when there is nothing
    usable.  Sets the status word and logs its transitions once."""
    sample_path = ts._claude_statusline_path() if path is None else ts.Path(path)
    current_ts = ts.time.time() if now_ts is None else now_ts
    with ts._claude_statusline_lock:
        status, document = ts.statusline_bridge.peek_sample(sample_path)
        if status == 'missing' and (not ts.statusline_bridge.config_path(sample_path.parent).exists()):
            status = 'not_installed'
        summary = None
        if status == 'ok':
            summary = ts.statusline_bridge.summarize_sample(document, current_ts)
            status = summary['status']
        view = {'status': status, 'ageS': summary['ageS'] if summary else None, 'claudeCodeVersion': summary['claudeCodeVersion'] if summary else None, 'claudeCodeActive': status == 'fresh', 'sessionMissing': 'five_hour' not in (summary['windows'] if summary else {}), 'weekMissing': 'seven_day' not in (summary['windows'] if summary else {})}
        ts._claude_statusline_status = status
        ts._claude_statusline_view = view
        if status != ts._claude_statusline_logged:
            ts.log.info('claude-statusline: %s -> %s', ts._claude_statusline_logged or 'start', status)
            ts._claude_statusline_logged = status
    if summary is None or not summary['windows']:
        return None
    return summary


def _valid_epoch_after(value, now_ts):
    return isinstance(value, (int, float)) and (not isinstance(value, bool)) and ts.math.isfinite(value) and (value > now_ts)


def _valid_pct(value):
    return isinstance(value, (int, float)) and (not isinstance(value, bool)) and ts.math.isfinite(value) and (0 <= value <= 100)


def _window_wins(candidate_reset, candidate_pct, incumbent_reset, incumbent_pct):
    """The spec's arbitration between two readings of one rate-limit
    window: the later reset is the newer window; within one window usage
    only accumulates, so the higher figure is the later one.  Ties keep
    the incumbent."""
    if incumbent_reset is None:
        return True
    if candidate_reset != incumbent_reset:
        return candidate_reset > incumbent_reset
    return candidate_pct > incumbent_pct


def _covers(window, probe_valid, probe_reset, probe_pct) -> bool:
    """May this fresh bridge window stand in for the probe's reading of
    it?  Only when it is at least as new: a later reset, or the same reset
    with a figure no lower -- a lower replay of the same window is older
    by the arbitration's own rule, and letting it slow the probe would
    hide usage from another device for up to 30 minutes."""
    if not probe_valid:
        return True
    if window['resets_at'] != probe_reset:
        return window['resets_at'] > probe_reset
    return window['pct'] >= probe_pct


def _merge_claude_statusline(claude, quota_cache, now_ts, path=None, flags=None):
    """Let the statusLine sample stand in for -- or ahead of -- the OAuth
    probe's session and general week figures.

    Each window is arbitrated separately against the probe's (and, for the
    week, the cache's) reading by :func:`_window_wins`, whether or not the
    sample is fresh: within a window usage only accumulates, so a stored
    60 % is a floor until that window resets, and a probe that says 40 %
    for the same reset is lagging, not newer. Freshness (Claude Code spoke
    within STATUSLINE_FRESH_S, judged per window) decides two things: a
    window that wins while stale is served as that floor but flagged
    (``sessionLive`` false, ``weekStaleFloor`` true) so the week reaches
    the screen with ``claudeWeekStale: true`` and the session -- which has
    no stale flag on the wire -- is withheld rather than shown as live,
    and neither reaches the cache, Max Tracker or the history as a new
    measurement; and both windows fresh and no older than the probe's
    own is ``bridged``, which lets the probe slow down.
    The model week has no statusLine counterpart and is never touched.
    """
    summary = ts._read_claude_statusline(path=path, now_ts=now_ts)
    windows = summary['windows'] if summary else {}
    if flags is not None:
        flags.update({'claudeCodeActive': bool(summary and summary['status'] == 'fresh'), 'sessionMissing': 'five_hour' not in windows, 'weekMissing': 'seven_day' not in windows})
    if summary is None:
        ts._claude_statusline_bridged = False
        return claude
    windows = summary['windows']
    merged = dict(claude)
    covered = 0
    five = windows.get('five_hour')
    probe_reset = claude.get('sessionResetAt')
    probe_pct = claude.get('sessionPct')
    probe_session = ts._valid_epoch_after(probe_reset, now_ts) and ts._valid_pct(probe_pct)
    if five is not None:
        if five['fresh'] and ts._covers(five, probe_session, probe_reset, probe_pct):
            covered += 1
        wins = not probe_session or ts._window_wins(five['resets_at'], five['pct'], probe_reset, probe_pct)
        if wins and (not five['fresh']) and probe_session:
            wins = False
        if wins:
            merged['sessionPct'] = five['pct']
            merged['sessionResetAt'] = five['resets_at']
            merged['sessionSource'] = 'statusline'
            merged['sessionLive'] = bool(five['fresh'])
    week = windows.get('seven_day')
    probe_reset = claude.get('weekResetAt')
    probe_pct = claude.get('weekPct')
    probe_week = ts._valid_epoch_after(probe_reset, now_ts) and ts._valid_pct(probe_pct) and isinstance(claude.get('weekIdentity'), str)
    if week is not None:
        if week['fresh'] and ts._covers(week, probe_week, probe_reset, probe_pct):
            covered += 1
        cached = quota_cache.latest('claude', 'general_weekly', now=now_ts)
        wins = not probe_week or ts._window_wins(week['resets_at'], week['pct'], probe_reset, probe_pct)
        if wins and cached is not None and ts._window_wins(cached.reset_at, cached.pct, week['resets_at'], week['pct']):
            wins = False
        if wins:
            merged['weekPct'] = week['pct']
            merged['weekResetAt'] = week['resets_at']
            merged['weekResetMin'] = max(0, int(round((week['resets_at'] - now_ts) / 60)))
            merged['weekObservedAt'] = int(week['at'])
            merged['weekIdentity'] = ts._quota_identity('claude', 'general_weekly')
            merged['weekSource'] = 'statusline'
            merged['weekStaleFloor'] = not week['fresh']
    ts._claude_statusline_bridged = covered == 2
    return merged


def _merge_claude_plan_usage(claude, quota_cache, now_ts, path=None):
    """Let a fresh official local week percentage beat an older OAuth picture.

    The local file lacks the reset time and the model pool. It may therefore
    only complement the general week when a still-valid, earlier
    authenticated cache entry carries the same pool's reset. The model quota
    stays honestly stale until the OAuth probe recovers.
    """
    local = ts._read_claude_plan_usage(path=path, now_ts=now_ts)
    if local is None:
        return claude
    existing_at = claude.get('weekObservedAt')
    if isinstance(existing_at, (int, float)) and (not isinstance(existing_at, bool)) and ts.math.isfinite(existing_at) and (existing_at >= local['observed_at']):
        ts._claude_plan_usage_status = 'oauth_newer'
        return claude
    cached = quota_cache.latest('claude', 'general_weekly', now=now_ts)
    if cached is None or cached.reset_at <= now_ts:
        ts._claude_plan_usage_status = 'fresh_without_reset'
        return claude
    existing_pct = claude.get('weekPct')
    if claude.get('weekResetAt') == cached.reset_at and ts._valid_pct(existing_pct) and (local['week_pct'] < existing_pct or (local['week_pct'] == existing_pct and claude.get('weekStaleFloor') is not True)):
        ts._claude_plan_usage_status = 'not_higher'
        return claude
    merged = dict(claude)
    merged.pop('weekStaleFloor', None)
    merged.update({'weekPct': local['week_pct'], 'weekResetAt': cached.reset_at, 'weekResetMin': max(0, int(round((cached.reset_at - now_ts) / 60))), 'weekObservedAt': local['observed_at'], 'weekIdentity': cached.identity})
    ts._claude_plan_usage_status = 'fresh_applied'
    return merged


def _note_keychain_reason(reason):
    """Publish the keychain outcome; one log line per change (OBS-04)."""
    ts._keychain_reason = reason
    unlogged = ts._keychain_reason_logged is ts._KEYCHAIN_UNLOGGED
    if unlogged or reason != ts._keychain_reason_logged:
        ts.log.info('claude-keychain: %s -> %s', 'start' if unlogged else ts._keychain_reason_logged or 'ok', reason or 'ok')
        ts._keychain_reason_logged = reason


def _read_keychain_oauth():
    """The keychain entry as ``(token, expires_at_ms)`` -- what ``/login`` wrote.

    OBS-20: a blanket ``except Exception`` used to fold "no ``security``
    binary", "the user clicked Deny on the keychain prompt", "the prompt sat
    unanswered until the timeout" and "the entry is not JSON" into one
    ``(None, None)``. Each cause is its own word now, published through
    ``_note_keychain_reason`` so the probe status and ``GET /`` can say
    which one, and the log says when it changed. Exit 44 is
    ``errSecItemNotFound`` (no entry: never logged in on this account);
    any other non-zero exit is the keychain refusing us — Deny on the
    prompt, or a locked keychain — which is the case the README coaches
    people through.
    """
    token = expires_at = None
    reason = None
    try:
        completed = ts.subprocess.run(['security', 'find-generic-password', '-s', 'Claude Code-credentials', '-w'], capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        reason = 'keychain_security_missing'
    except ts.subprocess.TimeoutExpired:
        reason = 'keychain_timeout'
    except OSError as error:
        reason = f'keychain_spawn_failed: {type(error).__name__}'
    else:
        if completed.returncode == 44:
            reason = 'keychain_no_entry'
        elif completed.returncode != 0:
            reason = f'keychain_denied_or_locked (exit {completed.returncode})'
        else:
            try:
                record = ts.json.loads((completed.stdout or '').strip())
                oauth = record.get('claudeAiOauth') or {}
                token = oauth.get('accessToken')
                expires_at = oauth.get('expiresAt')
            except (ValueError, AttributeError):
                reason = 'keychain_malformed'
            else:
                if not token:
                    reason = 'keychain_entry_without_token'
    ts._note_keychain_reason(reason)
    return (token, expires_at)


def _credentials_file_path():
    """Windows' credential store: ``%USERPROFILE%\\.claude\\.credentials.json``.

    Claude Code has no keychain integration on Windows, so ``claude login``
    writes the same ``{"claudeAiOauth": {...}}`` shape the macOS keychain
    holds to a plain file instead. ``Path.home()`` resolves to
    ``%USERPROFILE%`` there, so one expression covers both.
    """
    return ts.Path.home() / '.claude' / '.credentials.json'


def _read_credentials_file_oauth():
    """The Windows credential file as ``(token, expires_at_ms)``.

    Same record ``/login`` writes, same field names as the keychain — only
    the store differs. A missing or malformed file is not an error worth
    logging: it just means this host has no credential file, which is the
    normal case everywhere except Windows.
    """
    try:
        raw = ts._credentials_file_path().read_text(encoding='utf-8')
        oauth = ts.json.loads(raw).get('claudeAiOauth') or {}
        return (oauth.get('accessToken'), oauth.get('expiresAt'))
    except Exception:
        return (None, None)


def _read_oauth_candidates():
    """Read the platform's Claude Code credential store when opted in."""
    if ts._IS_WINDOWS:
        token, expires_at = ts._read_credentials_file_oauth()
    else:
        token, expires_at = ts._read_keychain_oauth()
    return [(token, expires_at)] if token else []


def _oauth_credential_snapshot(candidates, now_s=None):
    """Return saved-credential expiry readiness without exposing tokens."""
    if not candidates:
        return {'status': 'unavailable'}
    expiries = []
    for _token, raw_expiry in candidates:
        try:
            expiry_s = float(raw_expiry) / 1000
        except (TypeError, ValueError, OverflowError):
            continue
        if ts.math.isfinite(expiry_s) and expiry_s > 0:
            expiries.append(expiry_s)
    if not expiries:
        return {'status': 'unknown'}
    remaining_s = max(expiries) - (ts.time.time() if now_s is None else now_s)
    if remaining_s <= 0:
        return {'status': 'expired', 'expiresInMin': 0}
    remaining_min = max(1, int(ts.math.ceil(remaining_s / 60)))
    status = 'expiring' if remaining_s <= ts.CLAUDE_CREDENTIAL_WARNING_S else 'ready'
    return {'status': status, 'expiresInMin': remaining_min}


def _parse_reset_minutes(value: str, now_ts: float):
    """The reset header can be epoch seconds, seconds left or an ISO time."""
    try:
        n = float(value)
        remaining = n - now_ts if n > 1000000000.0 else n
        return max(0, int(round(remaining / 60)))
    except ValueError:
        pass
    try:
        dt = ts.datetime.fromisoformat(value.replace('Z', '+00:00'))
        return max(0, int(round((dt.timestamp() - now_ts) / 60)))
    except ValueError:
        return None


def _parse_reset_at(value: str, now_ts: float):
    """Normalize an epoch, seconds-remaining, or ISO reset to epoch seconds."""
    try:
        number = float(value)
        if not ts.math.isfinite(number) or number < 0:
            return None
        absolute = number if number > 1000000000.0 else now_ts + number
        return int(absolute)
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        parsed = ts.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return int(parsed.timestamp())
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_limit_headers(headers, now_ts):
    """Map Claude's named limit windows without guessing model identity."""
    found = {}
    unknown = set()
    model_labels = {'fable': 'FABLE · WEEK', 'opus': 'OPUS · WEEK', 'sonnet': 'SONNET · WEEK'}
    for name, value in headers.items():
        match = ts.re.match('(?i)anthropic-ratelimit-unified-(.+?)[-_](utilization|reset|resets[-_]at)$', name)
        if not match:
            continue
        raw = match.group(1).lower()
        named_model = next((model for model in model_labels if model in raw), None)
        if raw == '5h':
            window = 'session'
        elif named_model is not None or 'model' in raw:
            window = 'model'
            if named_model is not None:
                found['modelLabel'] = model_labels[named_model]
        elif raw in {'7d', 'week'}:
            window = 'week'
        else:
            sanitized = ts.re.sub('[^a-z0-9_-]', '', raw)[:64]
            if sanitized:
                unknown.add(sanitized)
            continue
        kind = match.group(2).lower()
        if kind == 'utilization':
            try:
                pct = float(value)
                found[f'{window}Pct'] = round(pct * 100 if pct <= 1.0 else pct, 1)
            except (TypeError, ValueError):
                pass
        else:
            reset_at = ts._parse_reset_at(value, now_ts)
            if reset_at is not None:
                found[f'{window}ResetAt'] = reset_at
                found[f'{window}ResetMin'] = max(0, int(round((reset_at - now_ts) / 60)))
    if unknown:
        found['unknownBuckets'] = sorted(unknown)
    observed_at = int(now_ts)
    for window, scope in (('week', 'general_weekly'), ('model', 'model_weekly')):
        if f'{window}Pct' in found and f'{window}ResetAt' in found:
            found[f'{window}ObservedAt'] = observed_at
            found[f'{window}Identity'] = ts._quota_identity('claude', scope)
    return found


def _parse_usage_limits(body, now_ts):
    """Map the read-only OAuth usage contract without inventing pool names."""
    if not isinstance(body, dict) or not isinstance(body.get('limits'), list):
        return {}
    found = {}
    model_labels = {'fable': 'FABLE · WEEK', 'opus': 'OPUS · WEEK', 'sonnet': 'SONNET · WEEK'}
    for limit in body['limits']:
        if not isinstance(limit, dict):
            continue
        kind = limit.get('kind')
        pct = limit.get('percent')
        reset_at = ts._parse_reset_at(limit.get('resets_at'), now_ts)
        if not isinstance(pct, (int, float)) or isinstance(pct, bool) or (not ts.math.isfinite(pct)) or (not 0 <= pct <= 100) or (reset_at is None) or (reset_at <= now_ts):
            continue
        if kind == 'session':
            prefix = 'session'
        elif kind == 'weekly_all':
            prefix = 'week'
        elif kind == 'weekly_scoped' and (limit.get('is_active') is True or (isinstance(pct, (int, float)) and pct > 0)):
            scope = limit.get('scope')
            model = scope.get('model') if isinstance(scope, dict) else None
            display = model.get('display_name') if isinstance(model, dict) else None
            normalized = display.strip().lower() if isinstance(display, str) else ''
            if normalized not in model_labels:
                continue
            prefix = 'model'
            found['modelLabel'] = model_labels[normalized]
        else:
            continue
        found[f'{prefix}Pct'] = round(float(pct), 1)
        found[f'{prefix}ResetAt'] = reset_at
        found[f'{prefix}ResetMin'] = max(0, int(round((reset_at - now_ts) / 60)))
        if prefix in {'week', 'model'}:
            scope_name = 'general_weekly' if prefix == 'week' else 'model_weekly'
            found[f'{prefix}ObservedAt'] = int(now_ts)
            found[f'{prefix}Identity'] = ts._quota_identity('claude', scope_name)
    return found


def _usage_request(token):
    return ts.urllib.request.Request('https://api.anthropic.com/api/oauth/usage', headers={'Authorization': f'Bearer {token}', 'anthropic-beta': 'oauth-2025-04-20', 'User-Agent': 'claude-cli/2.1.227 (external, cli)'})


def _load_probe_state_locked():
    """Load a persisted 429 rest once. The caller holds ``_limits_lock``:
    the status and cooldown it publishes must land in the same critical
    section as the streak and timestamp the resting cycle records right
    after (Codex review of #111), so ``GET /`` never pairs the persisted
    status with the initial streak and a ``null`` age."""
    if ts._probe_state_loaded:
        return
    ts._probe_state_loaded = True
    try:
        data = ts.json.loads(ts._PROBE_STATE_PATH.read_text(encoding='utf-8'))
        until = float(data.get('cooldown_until', 0.0))
    except (OSError, ValueError, TypeError):
        return
    if ts.math.isfinite(until) and until > ts.time.time():
        ts._probe_cooldown_until = until
        ts._probe_status = f'usage_http_429 + backoff_until_{ts.datetime.fromtimestamp(until):%H:%M} (persisted)'


def _save_probe_state(cooldown_until):
    try:
        ts._PROBE_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        ts._PROBE_STATE_PATH.write_text(ts.json.dumps({'cooldown_until': cooldown_until}), encoding='utf-8')
    except OSError:
        pass


def _hold_probe_lock():
    """Non-blocking exclusive lock; returns the file object or None.

    ``flock`` on macOS/Linux, ``msvcrt.locking`` on Windows -- the same
    gate, different system calls. Both are released when the file closes.
    """
    try:
        ts._PROBE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        handle = open(ts._PROBE_LOCK_PATH, 'w')
        if ts.fcntl is not None:
            ts.fcntl.flock(handle, ts.fcntl.LOCK_EX | ts.fcntl.LOCK_NB)
        elif ts.msvcrt is not None:
            handle.write('1')
            handle.flush()
            handle.seek(0)
            ts.msvcrt.locking(handle.fileno(), ts.msvcrt.LK_NBLCK, 1)
        return handle
    except OSError:
        try:
            handle.close()
        except UnboundLocalError:
            pass
        return None


class _ProbeOutcome:
    """One probe cycle's evidence, assembled off the shared globals.

    OBS-18 (c): the status used to be built with ``+=`` on the probe
    thread while HTTP threads read it unlocked, so ``GET /`` could serve
    half a status ("usage_http_401" with the "; fallback_…" suffix still
    to come). The cycle now writes here and ``_publish_probe_outcome``
    swaps everything in at once, under ``_limits_lock``. Headers start
    empty every cycle (OBS-18 b): a cycle that never reaches the fallback
    probe leaves no hours-old header names beside a current failure. A
    429 sets ``cooldown_until`` here too, so the rest is published in the
    same section as the status that explains it (Codex review of #111).
    """

    def __init__(self, status):
        self.status = status
        self.headers = []
        self.unknown_buckets = []
        self.credential = None
        self.cooldown_until = None


def _note_probe_schedule_locked(refreshed):
    """Streak and timestamp for one finished cycle. Caller holds the lock."""
    ts._probe_failure_streak = 0 if refreshed else ts._probe_failure_streak + 1
    ts._last_probed = ts.time.monotonic()
    ts._probe_cycle_published = True


def _publish_probe_outcome(outcome, refreshed):
    """Status, evidence, credential AND the backoff for the next cycle, in
    one critical section, so a reader never pairs them across cycles."""
    with ts._limits_lock:
        ts._probe_status = outcome.status
        ts._probe_headers = list(outcome.headers)
        ts._probe_unknown_buckets = list(outcome.unknown_buckets)
        if outcome.credential is not None:
            ts._claude_credential = outcome.credential
        if outcome.cooldown_until is not None:
            ts._probe_cooldown_until = outcome.cooldown_until
        ts._note_probe_schedule_locked(refreshed)


def _publish_probe_status(status):
    """A status-only outcome (nothing was probed, or the probe crashed).

    The header evidence is the most recent cycle's, and this cycle saw
    none: publish it empty rather than leave an earlier fallback's names
    and unknown buckets beside the new status (Codex review of #111).
    The credential block stays: it describes the saved credential, not
    the cycle. The miss still counts for the backoff.
    """
    with ts._limits_lock:
        ts._probe_status = status
        ts._probe_headers = []
        ts._probe_unknown_buckets = []
        ts._note_probe_schedule_locked(False)


def _probe_view():
    """Every correlated probe field for ``GET /``, copied under ONE lock.

    OBS-18 (a): the backoff behind ``claudeProbe``, content-free. Dashes
    on the screen used to look the same whether the probe was failing
    every four minutes or resting at 960 s after a streak; ``GET /`` now
    says which. Status, evidence, credential and backoff are read in the
    same critical section the probe thread publishes them in, so the
    payload never pairs an old status with a new cycle's numbers.
    """
    with ts._limits_lock:
        status = ts._probe_status
        credential = dict(ts._claude_credential)
        if not ts._claude_oauth_probe_enabled:
            status = 'disabled'
            credential = {'status': 'not_required'}
        headers = list(ts._probe_headers)
        unknown = list(ts._probe_unknown_buckets)
        streak = ts._probe_failure_streak
        interval_s = ts._probe_interval_s()
        probed_at = ts._last_probed
        cooldown_left = ts._probe_cooldown_until - ts.time.time()
    return {'claudeProbe': status, 'claudeProbeStreak': streak, 'claudeProbeIntervalS': int(interval_s), 'claudeProbeCooldownLeftS': int(ts.math.ceil(cooldown_left)) if cooldown_left > 0 else None, 'claudeProbeAgeS': int(ts.time.monotonic() - probed_at) if probed_at else None, 'claudeCredential': credential, 'ratelimitHeaders': headers, 'unknownRateLimitBuckets': unknown}


def _probe_diagnostics():
    """The backoff fields of :func:`_probe_view` alone (tests, smoke)."""
    view = ts._probe_view()
    return {key: view[key] for key in ('claudeProbeStreak', 'claudeProbeIntervalS', 'claudeProbeCooldownLeftS', 'claudeProbeAgeS')}


def _probe_limits():
    """One minimal API call; returns {sessionPct, sessionResetMin,
    weekPct, weekResetMin} or None if anything is missing along the way."""
    with ts._limits_lock:
        ts._load_probe_state_locked()
        resting = ts.time.time() < ts._probe_cooldown_until
        if resting:
            ts._note_probe_schedule_locked(False)
    if resting:
        return None
    lock = ts._hold_probe_lock()
    if lock is None:
        ts._publish_probe_status('probe_held_by_other_instance')
        return None
    try:
        return ts._probe_limits_locked()
    finally:
        lock.close()


def _probe_limits_locked():
    """Run one cycle and publish its evidence once (see _ProbeOutcome).

    A cycle that raises publishes nothing itself: ``_refresh_limits``
    records the crash as its own status, with empty header evidence.
    """
    outcome = ts._ProbeOutcome(ts._probe_status)
    found = ts._probe_cycle(outcome)
    ts._publish_probe_outcome(outcome, bool(found))
    return found


def _probe_cycle(outcome):
    candidates = ts._read_oauth_candidates()
    outcome.credential = ts._oauth_credential_snapshot(candidates)
    if not candidates:
        outcome.status = 'no_claude_oauth_token'
        if ts._keychain_reason and (not ts._IS_WINDOWS):
            outcome.status += f': {ts._keychain_reason}'
            outcome.credential = dict(outcome.credential, reason=ts._keychain_reason)
        return None
    for candidate, expires_at in candidates:
        if candidate in ts._dead_tokens:
            outcome.status = 'token_dead_awaiting_refresh'
            continue
        if expires_at and expires_at / 1000 < ts.time.time():
            outcome.status = f'token_expired_{ts.datetime.fromtimestamp(expires_at / 1000):%H:%M}'
            continue
        try:
            with ts.urllib.request.urlopen(ts._usage_request(candidate), timeout=15) as resp:
                usage = ts.json.load(resp)
        except ts.urllib.error.HTTPError as error:
            outcome.status = f'usage_http_{error.code}'
            if error.code == 429:
                retry_after = 0
                try:
                    retry_after = int((error.headers or {}).get('Retry-After', 0))
                except (TypeError, ValueError):
                    retry_after = 0
                outcome.cooldown_until = ts.time.time() + max(retry_after, 600)
                outcome.status = f'usage_http_429 + backoff_until_{ts.datetime.fromtimestamp(outcome.cooldown_until):%H:%M}'
                ts._save_probe_state(outcome.cooldown_until)
                return None
            if error.code in (401, 403):
                ts._dead_tokens[candidate] = f'http_{error.code}'
                while len(ts._dead_tokens) > 8:
                    ts._dead_tokens.pop(next(iter(ts._dead_tokens)))
                continue
            break
        except Exception as error:
            outcome.status = f'usage_request_failed: {type(error).__name__}'
            break
        else:
            found = ts._parse_usage_limits(usage, ts.time.time())
            if found:
                outcome.status = 'usage_http_200 + ok'
                return found
            outcome.status = 'usage_http_200 + no_mapped_limits'
            break
    return None


def _probe_interval_s():
    """Back off on repeated failures: 240 -> 480 -> 960 s (cap).

    A dead token used to hammer the API every other minute for hours --
    that pattern triggered a 429 penalty box. A successful probe restores
    the cadence.
    """
    if ts._probe_status.startswith(('no_claude_oauth_token', 'token_expired_', 'token_dead_awaiting_refresh')):
        return ts.AUTH_RECOVERY_EVERY_S
    if ts._claude_statusline_bridged and ts._probe_status == 'usage_http_200 + ok':
        return ts.PROBE_WHEN_BRIDGED_S
    return ts.LIMITS_EVERY_S * 2 ** min(ts._probe_failure_streak, 2)


def _refresh_limits():
    with ts._limits_lock:
        ts._probe_cycle_published = False
    try:
        refreshed = ts._probe_limits()
    except Exception as e:
        refreshed = None
        crashed = f'probe_crashed: {type(e).__name__}'
        if ts._probe_status != crashed:
            ts.log.exception('the claude probe crashed (status was %s)', ts._probe_status)
        ts._publish_probe_status(crashed)
    if ts._probe_status != ts._probe_status_logged:
        ts.log.info('claude-probe: %s -> %s', ts._probe_status_logged or 'start', ts._probe_status)
        ts._probe_status_logged = ts._probe_status
    with ts._limits_lock:
        if not ts._probe_cycle_published:
            ts._note_probe_schedule_locked(refreshed)
        ts._probe_cycle_published = False
        ts._last_limits = refreshed
        ts._limits_refreshing = False


def get_limits():
    if not ts._claude_oauth_probe_enabled:
        return None
    with ts._limits_lock:
        if (ts._last_probed == 0.0 or ts.time.monotonic() - ts._last_probed > ts._probe_interval_s()) and (not ts._limits_refreshing):
            ts._limits_refreshing = True
            ts.threading.Thread(target=ts._refresh_limits, name='claude-limit-probe', daemon=True).start()
        return ts._last_limits
