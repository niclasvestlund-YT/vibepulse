"""Extracted tokenserver implementation; shared state remains on the service module."""

import sys

ts = (sys.modules[f"{__package__}.tokenserver"] if __package__
      else sys.modules.get("tokenserver", sys.modules["__main__"]))

def _codex_window(win, now_ts):
    """{used_percent, window_minutes, resets_at} -> (pct, reset_min) or None."""
    if not isinstance(win, dict):
        return None
    pct = win.get('used_percent')
    resets_at = win.get('resets_at')
    window_minutes = win.get('window_minutes')
    if not isinstance(pct, (int, float)) or isinstance(pct, bool) or (not ts.math.isfinite(pct)) or (not 0 <= pct <= 100) or (not isinstance(window_minutes, (int, float))) or isinstance(window_minutes, bool) or (not ts.math.isfinite(window_minutes)):
        return None
    if not isinstance(resets_at, (int, float)) or isinstance(resets_at, bool) or (not ts.math.isfinite(resets_at)) or (resets_at <= now_ts):
        return None
    reset_at = int(resets_at)
    reset_min = max(0, int(round((reset_at - now_ts) / 60)))
    return (round(float(pct), 1), reset_min, window_minutes)


def _codex_general_observation(rate_limits, observed_at, now_ts):
    """Classify an authoritative unnamed weekly Codex observation."""
    if not isinstance(rate_limits, dict):
        return None
    limit_name = rate_limits.get('limit_name')
    if limit_name is not None:
        if not isinstance(limit_name, str) or limit_name:
            return None
    if not isinstance(observed_at, int) or isinstance(observed_at, bool):
        return None
    for key in ('primary', 'secondary'):
        parsed = ts._codex_window(rate_limits.get(key), now_ts)
        if parsed is None:
            continue
        pct, _reset_min, window_minutes = parsed
        if window_minutes != ts.CODEX_WEEK_MINUTES:
            continue
        reset_at = int(rate_limits[key]['resets_at'])
        raw_identity = rate_limits.get('limit_id')
        return {'pct': pct, 'reset_at': reset_at, 'observed_at': int(observed_at), 'identity': ts._quota_identity('codex', 'general_weekly', raw_identity), 'window_minutes': window_minutes}
    return None


def _codex_session_observation(rate_limits, observed_at, now_ts):
    if not isinstance(rate_limits, dict) or not isinstance(observed_at, int):
        return None
    for key in ('primary', 'secondary'):
        parsed = ts._codex_window(rate_limits.get(key), now_ts)
        if parsed is None:
            continue
        pct, reset_min, window_minutes = parsed
        if window_minutes <= 600:
            return {'pct': pct, 'reset_min': reset_min, 'observed_at': observed_at, 'window_minutes': window_minutes}
    return None


def _camel_codex_window(window):
    """Convert app-server camelCase windows to the rollout representation."""
    if not isinstance(window, dict):
        return None
    return {'used_percent': window.get('usedPercent'), 'window_minutes': window.get('windowDurationMins'), 'resets_at': window.get('resetsAt')}


def _parse_codex_rate_limits_response(body, observed_at, now_ts):
    """Map account/rateLimits/read, the same snapshot Codex UI displays."""
    if not isinstance(body, dict):
        return {}
    buckets = body.get('rateLimitsByLimitId')
    rate_limits = buckets.get('codex') if isinstance(buckets, dict) else None
    if not isinstance(rate_limits, dict):
        rate_limits = body.get('rateLimits')
    if not isinstance(rate_limits, dict):
        return {}
    normalized = {'limit_id': rate_limits.get('limitId'), 'limit_name': rate_limits.get('limitName'), 'primary': ts._camel_codex_window(rate_limits.get('primary')), 'secondary': ts._camel_codex_window(rate_limits.get('secondary'))}
    weekly = ts._codex_general_observation(normalized, observed_at=observed_at, now_ts=now_ts)
    if weekly is None:
        return {}
    out = {'codexWeekPct': weekly['pct'], 'codexWeekResetAt': weekly['reset_at'], 'codexWeekObservedAt': weekly['observed_at'], 'codexWeekIdentity': weekly['identity'], 'codexWeekStale': False, 'codexWeekWindowMinutes': weekly['window_minutes']}
    session = ts._codex_session_observation(normalized, observed_at=observed_at, now_ts=now_ts)
    if session is not None:
        out.update({'codexSessionPct': session['pct'], 'codexSessionResetMin': session['reset_min'], 'codexSessionWindowMinutes': session['window_minutes']})
    return out


def _codex_app_server_command():
    return ts.resolve_codex_executable()


def _pump_lines(stream):
    """Lines from ``stream`` in a queue, read by a daemon thread.

    ``select`` would not do: on Windows ``select()`` takes only sockets,
    never pipes, so the app-server read raised there instead of fetching
    the Codex quota. A thread blocking in ``readline`` gives the same
    non-blocking read on every platform.

    The thread is a daemon and owns nothing: if the app server dies -- or
    we kill it in ``finally`` -- ``readline`` returns empty and the thread
    ends by itself. ``None`` in the queue is the EOF sentinel, so the
    reader need not wait out its whole deadline when the stream is already
    closed.
    """
    lines = ts.queue.Queue()

    def pump():
        try:
            while True:
                line = stream.readline()
                if not line:
                    break
                lines.put(line)
        except (OSError, ValueError):
            pass
        finally:
            lines.put(None)
    ts.threading.Thread(target=pump, daemon=True, name='codex-app-server-reader').start()
    return lines


def _read_codex_app_server_limits(timeout_s=ts.CODEX_APP_SERVER_TIMEOUT_S):
    """Read Codex's current quota snapshot through its local app protocol."""
    executable = ts._codex_app_server_command()
    if executable is None:
        return {}
    if isinstance(executable, (str, ts.os.PathLike)):
        command = [executable]
    elif isinstance(executable, (list, tuple)):
        command = list(executable)
    else:
        return {}
    if not command or not all((isinstance(part, (str, ts.os.PathLike)) for part in command)):
        return {}
    process = None
    try:
        process = ts.subprocess.Popen(command + ['app-server', '--listen', 'stdio://'], stdin=ts.subprocess.PIPE, stdout=ts.subprocess.PIPE, stderr=ts.subprocess.DEVNULL, text=True, bufsize=1)

        def send(message):
            process.stdin.write(ts.json.dumps(message) + '\n')
            process.stdin.flush()
        send({'id': 1, 'method': 'initialize', 'params': {'clientInfo': {'name': 'vibepulse', 'version': '1'}, 'capabilities': {}}})
        lines = ts._pump_lines(process.stdout)
        requested = False
        deadline = ts.time.monotonic() + timeout_s
        while True:
            remaining = deadline - ts.time.monotonic()
            if remaining <= 0:
                break
            try:
                line = lines.get(timeout=min(0.25, remaining))
            except ts.queue.Empty:
                if process.poll() is not None:
                    break
                continue
            if line is None:
                break
            try:
                message = ts.json.loads(line)
            except ts.json.JSONDecodeError:
                continue
            if message.get('id') == 1 and (not requested):
                send({'method': 'initialized', 'params': {}})
                send({'id': 2, 'method': 'account/rateLimits/read'})
                requested = True
            elif message.get('id') == 2:
                return ts._parse_codex_rate_limits_response(message.get('result'), observed_at=int(ts.time.time()), now_ts=ts.time.time())
    except (OSError, ValueError, BrokenPipeError):
        return {}
    finally:
        if process is not None:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=1)
                except ts.subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=1)
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
    return {}


def _read_latest_rate_limits(path: ts.Path, block_size=64 * 1024, max_bytes=ts.CODEX_LIMIT_SCAN_BYTES):
    """Read a rollout backwards and stop at its newest rate-limit event.

    Active Codex rollouts can grow past 100 MB. Reading and splitting the
    complete file on every display poll is both slow and memory hungry, while
    the relevant event is normally within the final few kilobytes.
    """
    max_bytes = min(max_bytes, ts.CODEX_LIMIT_SCAN_BYTES)
    try:
        with path.open('rb') as source:
            source.seek(0, ts.os.SEEK_END)
            position = source.tell()
            fragment = b''
            remaining = max_bytes
            while position > 0 and remaining > 0:
                read_size = min(block_size, position, remaining)
                position -= read_size
                remaining -= read_size
                source.seek(position)
                parts = (source.read(read_size) + fragment).split(b'\n')
                fragment = parts.pop(0)
                for raw_line in reversed(parts):
                    if b'"rate_limits"' not in raw_line:
                        continue
                    try:
                        found = ts._codex_rollout_rate_limits(ts.json.loads(raw_line))
                    except (ts.json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if found:
                        return found
            if position == 0 and b'"rate_limits"' in fragment:
                try:
                    return ts._codex_rollout_rate_limits(ts.json.loads(fragment))
                except (ts.json.JSONDecodeError, UnicodeDecodeError):
                    pass
    except OSError:
        pass
    return None


def _read_codex_observations(path: ts.Path, now_ts, block_size=64 * 1024, max_bytes=ts.CODEX_LIMIT_SCAN_BYTES):
    """Return newest general/session observations within a bounded tail."""
    max_bytes = min(max_bytes, ts.CODEX_LIMIT_SCAN_BYTES)
    general = None
    session = None
    try:
        with path.open('rb') as source:
            source.seek(0, ts.os.SEEK_END)
            position = source.tell()
            fragment = b''
            remaining = max_bytes
            while position > 0 and remaining > 0:
                read_size = min(block_size, position, remaining)
                position -= read_size
                remaining -= read_size
                source.seek(position)
                parts = (source.read(read_size) + fragment).split(b'\n')
                fragment = parts.pop(0)
                for raw_line in reversed(parts):
                    if b'"rate_limits"' not in raw_line:
                        continue
                    try:
                        event = ts.json.loads(raw_line)
                    except (ts.json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    limits = ts._codex_rollout_rate_limits(event)
                    observed_at = ts._observation_timestamp(event.get('timestamp')) if isinstance(event, dict) else None
                    if limits is None or observed_at is None:
                        continue
                    if general is None:
                        general = ts._codex_general_observation(limits, observed_at, now_ts)
                    if session is None:
                        session = ts._codex_session_observation(limits, observed_at, now_ts)
                    if general is not None and session is not None:
                        return (general, session)
            if position == 0 and b'"rate_limits"' in fragment:
                try:
                    event = ts.json.loads(fragment)
                except (ts.json.JSONDecodeError, UnicodeDecodeError):
                    event = None
                limits = ts._codex_rollout_rate_limits(event)
                observed_at = ts._observation_timestamp(event.get('timestamp')) if isinstance(event, dict) else None
                if limits is not None and observed_at is not None:
                    if general is None:
                        general = ts._codex_general_observation(limits, observed_at, now_ts)
                    if session is None:
                        session = ts._codex_session_observation(limits, observed_at, now_ts)
    except OSError:
        pass
    return (general, session)


def _scan_codex_limits():
    """The latest rate_limits snapshot from the newest rollout files."""
    if not ts.CODEX_SESSIONS.is_dir():
        return {}
    try:
        newest = sorted(ts.CODEX_SESSIONS.glob('**/rollout-*.jsonl'), key=lambda p: p.stat().st_mtime, reverse=True)[:20]
    except OSError:
        return {}
    now_ts = ts.time.time()
    weekly_candidates = []
    session_candidates = []
    for path in newest:
        weekly, session = ts._read_codex_observations(path, now_ts)
        if weekly is not None:
            weekly_candidates.append(weekly)
        if session is not None:
            session_candidates.append(session)
    out = {}
    if weekly_candidates:
        weekly = max(weekly_candidates, key=lambda item: item['observed_at'])
        out.update({'codexWeekPct': weekly['pct'], 'codexWeekResetAt': weekly['reset_at'], 'codexWeekObservedAt': weekly['observed_at'], 'codexWeekIdentity': weekly['identity'], 'codexWeekStale': False, 'codexWeekWindowMinutes': weekly['window_minutes']})
    if session_candidates:
        session = max(session_candidates, key=lambda item: item['observed_at'])
        out.update({'codexSessionPct': session['pct'], 'codexSessionResetMin': session['reset_min'], 'codexSessionWindowMinutes': session['window_minutes']})
    return out


def _refresh_codex_limits():
    try:
        refreshed = ts._read_codex_app_server_limits(timeout_s=ts.CODEX_APP_SERVER_TIMEOUT_S)
        if not refreshed:
            refreshed = ts._scan_codex_limits()
    except Exception:
        refreshed = {}
    with ts._codex_limits_lock:
        ts._last_codex_limits = refreshed
        ts._last_codex_read = ts.time.monotonic()
        ts._codex_refreshing = False


def _read_codex_limits():
    with ts._codex_limits_lock:
        if (ts._last_codex_read == 0.0 or ts.time.monotonic() - ts._last_codex_read > ts.CODEX_LIMITS_EVERY_S) and (not ts._codex_refreshing):
            ts._codex_refreshing = True
            ts.threading.Thread(target=ts._refresh_codex_limits, name='codex-limit-scan', daemon=True).start()
        return dict(ts._last_codex_limits or {})
