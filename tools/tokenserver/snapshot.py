"""Extracted tokenserver implementation; shared state remains on the service module."""

import sys

ts = (sys.modules[f"{__package__}.tokenserver"] if __package__
      else sys.modules.get("tokenserver", sys.modules["__main__"]))

def _reset_at(now_ts, reset_minutes):
    if not isinstance(reset_minutes, (int, float)) or isinstance(reset_minutes, bool) or reset_minutes < 0:
        return None
    return now_ts + reset_minutes * 60


def _reset_minutes(reset_at, now_ts):
    if not isinstance(reset_at, (int, float)) or isinstance(reset_at, bool) or reset_at <= now_ts:
        return None
    return max(0, int(round((reset_at - now_ts) / 60)))


def _quota_record_key(record):
    return (record.provider, record.scope, record.identity)


def _quota_cache_writer(cache):
    """Drain changed records through one background writer per cache."""
    while True:
        with ts._quota_writer_lock:
            state = ts._quota_writers.get(cache)
            if state is None or not state['queued']:
                if state is not None:
                    state['running'] = False
                return
            key = next(iter(state['queued']))
            record = state['queued'].pop(key)
            state['inflight'][key] = record
        try:
            persisted = cache.put(record)
        except Exception:
            persisted = False
        with ts._quota_writer_lock:
            state = ts._quota_writers.get(cache)
            if state is None:
                continue
            if state['inflight'].get(key) == record:
                del state['inflight'][key]
            if persisted:
                state['persisted'][key] = record


def _persist_quota_records_async(cache, records):
    """Queue changed live observations without blocking the serving thread."""
    records = tuple((record for record in records if record is not None))
    if not records:
        return
    start_writer = False
    with ts._quota_writer_lock:
        state = ts._quota_writers.get(cache)
        if state is None:
            state = {'queued': {}, 'inflight': {}, 'persisted': {}, 'running': False}
            ts._quota_writers[cache] = state
        for record in records:
            key = ts._quota_record_key(record)
            if state['persisted'].get(key) == record or state['inflight'].get(key) == record or state['queued'].get(key) == record:
                continue
            state['queued'][key] = record
        if state['queued'] and (not state['running']):
            state['running'] = True
            start_writer = True
    if start_writer:
        ts.threading.Thread(target=ts._quota_cache_writer, args=(cache,), name='quota-cache-writer', daemon=True).start()


def _max_tracker_writer(store):
    while True:
        with ts._max_tracker_writer_lock:
            if not ts._max_tracker_dirty:
                ts._max_tracker_writer_running = False
                return
            ts._max_tracker_dirty = False
        try:
            store.save()
            if ts._last_save_error_logged is not None:
                ts.log.info('max-tracker: save succeeded again after %.0f s', ts.time.monotonic() - (ts._max_tracker_save_failing_since or ts.time.monotonic()))
                ts._last_save_error_logged = None
            ts._max_tracker_save_failing_since = None
        except Exception:
            now = ts.time.monotonic()
            if ts._max_tracker_save_failing_since is None:
                ts._max_tracker_save_failing_since = now
            if ts._last_save_error_logged is None or now - ts._last_save_error_logged >= ts._ERROR_LOG_THROTTLE_S:
                ts._last_save_error_logged = now
                ts.log.exception('max-tracker: save failed — the observations stay in memory and the next attempt is coming')
            with ts._max_tracker_writer_lock:
                ts._max_tracker_dirty = True
                ts._max_tracker_writer_running = False
            return


def _mark_max_tracker_dirty(store):
    """Queue an atomic MaxTrackerStore.save() off the calling thread."""
    start_writer = False
    with ts._max_tracker_writer_lock:
        ts._max_tracker_dirty = True
        if not ts._max_tracker_writer_running:
            ts._max_tracker_writer_running = True
            start_writer = True
    if start_writer:
        ts.threading.Thread(target=ts._max_tracker_writer, args=(store,), name='max-tracker-writer', daemon=True).start()


def _valid_window_minutes(value):
    return isinstance(value, (int, float)) and (not isinstance(value, bool)) and ts.math.isfinite(value) and (value > 0)


def _note_quota_regression(provider, scope, live_pct, cached, now_ts):
    key = (provider, scope, cached.reset_at)
    with ts._quota_regressions_lock:
        if key in ts._quota_regressions:
            return
        ts._quota_regressions[key] = {'provider': provider, 'scope': scope, 'livePct': round(float(live_pct), 1), 'cachedPct': round(float(cached.pct), 1), 'resetAt': cached.reset_at, 'at': int(now_ts)}
        for stale_key in [k for k, v in ts._quota_regressions.items() if v['resetAt'] <= now_ts]:
            ts._quota_regressions.pop(stale_key, None)
    ts.log.warning('%s %s: live %.1f%% is below the cached %.1f%% for the same reset (%d) -- OBS-39 evidence, the live reading still wins', provider, scope, live_pct, cached.pct, cached.reset_at)


def _quota_regressions_view(now_ts=None):
    """The unexpired entries, pruned at read time too: a quiet service
    must not keep serving evidence about a window that has reset."""
    now_ts = ts.time.time() if now_ts is None else now_ts
    with ts._quota_regressions_lock:
        for stale_key in [k for k, v in ts._quota_regressions.items() if v['resetAt'] <= now_ts]:
            ts._quota_regressions.pop(stale_key, None)
        return sorted((dict(v) for v in ts._quota_regressions.values()), key=lambda v: v['at'])


def _resolve_weekly_quota(source, provider, scope, prefix, quota_cache, now_ts, label_key=None):
    """Resolve authoritative live truth, otherwise an unexpired cache row."""
    pct = source.get(f'{prefix}Pct')
    reset_at = source.get(f'{prefix}ResetAt')
    observed_at = source.get(f'{prefix}ObservedAt')
    identity = source.get(f'{prefix}Identity')
    live = isinstance(pct, (int, float)) and (not isinstance(pct, bool)) and ts.math.isfinite(pct) and (0 <= pct <= 100) and isinstance(reset_at, (int, float)) and (not isinstance(reset_at, bool)) and ts.math.isfinite(reset_at) and (reset_at > now_ts) and isinstance(observed_at, (int, float)) and (not isinstance(observed_at, bool)) and ts.math.isfinite(observed_at) and isinstance(identity, str) and bool(identity)
    if live and source.get(f'{prefix}StaleFloor') is True:
        return {'pct': round(float(pct), 1), 'reset_at': int(reset_at), 'observed_at': int(observed_at), 'label': None, 'stale': True, 'live': False, 'cache_record': None}
    if live:
        cached = quota_cache.latest(provider, scope, now=now_ts)
        if cached is not None and cached.reset_at == int(reset_at) and (cached.pct > float(pct)):
            ts._note_quota_regression(provider, scope, pct, cached, now_ts)
        label = source.get(label_key) if label_key else None
        record = ts.CachedQuota(provider=provider, scope=scope, identity=identity, pct=float(pct), reset_at=int(reset_at), observed_at=int(observed_at), label=label if isinstance(label, str) else None)
        return {'pct': round(float(pct), 1), 'reset_at': int(reset_at), 'observed_at': int(observed_at), 'label': record.label, 'stale': False, 'live': True, 'cache_record': record}
    cached = quota_cache.latest(provider, scope, now=now_ts)
    if cached is not None:
        return {'pct': round(float(cached.pct), 1), 'reset_at': cached.reset_at, 'observed_at': cached.observed_at, 'label': cached.label, 'stale': True, 'live': False, 'cache_record': None}
    return {'pct': None, 'reset_at': None, 'label': None, 'stale': False, 'live': False, 'cache_record': None}


def _add_forecast(result, prefix, forecast):
    result[f'{prefix}ForecastState'] = forecast.state
    result[f'{prefix}ForecastPctAtReset'] = forecast.pct_at_reset
    result[f'{prefix}ForecastPaceFactor'] = forecast.pace_factor
    result[f'{prefix}ForecastAt'] = forecast.exhausts_at
    result[f'{prefix}ForecastOffsetMin'] = forecast.offset_minutes


def _refresh_usage_totals(projects_dir, max_tracker_store=None):
    try:
        refreshed = ts._compute(projects_dir, max_tracker_store)
    except Exception:
        refreshed = None
        now = ts.time.monotonic()
        if ts._compute_failing_since is None:
            ts._compute_failing_since = now
        if ts._last_compute_error_logged is None or now - ts._last_compute_error_logged >= ts._ERROR_LOG_THROTTLE_S:
            ts._last_compute_error_logged = now
            ts.log.exception('usage recompute crashed — /api/tokens serves frozen figures until it succeeds again')
    else:
        if ts._compute_failing_since is not None:
            ts.log.info('usage recompute healthy again after %.0f s', ts.time.monotonic() - ts._compute_failing_since)
            ts._compute_failing_since = None
            ts._last_compute_error_logged = None
    with ts._cache_lock:
        if refreshed is not None:
            ts._last_result = refreshed
            ts._last_result_at = ts.time.monotonic()
        ts._last_computed = ts.time.monotonic()
        ts._snapshot_refreshing = False


def _usage_totals_state_locked(have_result):
    """The additive ``usageTotals`` block, on ``/api/tokens`` and ``GET /``.

    ``have_result`` is whether the counters in the payload being built
    are a completed scan (True) or placeholder zeros (False). The caller
    decides that UNDER ``_cache_lock`` from the same read that picked the
    counters, so the block can never describe a different snapshot than
    the one it rides on (a first scan that landed between the two reads
    used to label zeros ``ready``, and the publisher would have sent
    them). Three states plus one honest flag (issue #62):

    ``refreshing``
        The first history scan has not finished. ``placeholder`` is true:
        the counters are zeros, not measurements. ``sinceS`` is how long
        the service has been up. Quota percentages in the same payload are
        live: they come from the probe and the quota cache, not the scan.
    ``ready``
        The counters are the last completed scan, ``ageS`` seconds old.
    ``failing``
        The recompute is crashing (OBS-08). With a completed scan behind
        it the counters are frozen at ``ageS`` old; without one they are
        still placeholders (``placeholder`` true, ``sinceS``), and the
        state says *failing*, not refreshing, so a hook or doctor does not
        call a broken scan a warm-up. ``usageComputeOk`` /
        ``usageComputeFailingForS`` on ``GET /`` carry the detail.
    """
    now = ts.time.monotonic()
    failing = ts._compute_failing_since is not None
    if not have_result:
        return {'state': 'failing' if failing else 'refreshing', 'sinceS': int(now - ts._SERVER_STARTED_MONO), 'placeholder': True}
    age = int(now - ts._last_result_at) if ts._last_result_at is not None else None
    return {'state': 'failing' if failing else 'ready', 'ageS': age, 'placeholder': False}


def _usage_totals_state():
    """``GET /``'s view of the block: one consistent read under the lock."""
    with ts._cache_lock:
        return ts._usage_totals_state_locked(ts._last_result is not None)


def usage_totals_are_placeholders(payload):
    """True when a ``/api/tokens`` payload's counters are not measurements.

    The one question every consumer has to ask before treating the volume
    counters as numbers: the publisher (never relay a placeholder), the
    handler (never hand one to a client that would apply it), and any
    tool reading the endpoint.
    """
    if not isinstance(payload, dict):
        return False
    totals = payload.get('usageTotals')
    return isinstance(totals, dict) and totals.get('placeholder') is True


def _startup_totals_placeholder(projects_dir):
    """What ``/api/tokens`` serves for the volume counters until the first
    scan completes.

    The firmware contract requires the four counters to be numbers
    (tokens_parse.c: ``if (!num(root, "dayTokens", &day)) goto done;``),
    so an honest ``null`` is not an option there. Zeros it is, with
    ``usageTotals.state == "refreshing"`` saying so in the same payload;
    ``claudeSourcePresent`` keeps its own meaning (is there a Claude
    directory at all). The value block is the real builder fed zero
    volume, so its ``state``/``cost_source`` are exactly what a genuinely
    empty month would produce.
    """
    return {'v': 1, 'dayTokens': 0, 'dayTokensPerHour': 0, 'daySessions': 0, 'monthTokens': 0, 'claudeSourcePresent': projects_dir.is_dir(), 'value': ts.value_meter.build_payload(0.0, 0, 0, claude_plan=ts._claude_plan, codex_plan=ts._codex_plan, plan_costs=ts._plan_costs, table=ts._price_table, claude_usd=0.0, codex_usd=0.0), 'at': ts.datetime.now().astimezone().isoformat(timespec='seconds')}


def _start_usage_refresh(projects_dir, max_tracker_store, name):
    """Start one background recompute. Caller holds ``_cache_lock`` and has
    already set ``_snapshot_refreshing``; this only spawns the thread."""
    ts.threading.Thread(target=ts._refresh_usage_totals, args=(projects_dir, max_tracker_store), name=name, daemon=True).start()


def get_snapshot(projects_dir: ts.Path, history=None, now_ts=None, quota_cache=None, max_tracker_store=None):
    """Build the /api/tokens v2 payload.

    ``max_tracker_store`` is the Max Tracker live-rollup hook: omitted
    (``None``, the default), every Max Tracker call below is a no-op, which
    keeps every existing caller -- and every test that predates Max Tracker
    -- byte-identical. Only Handler.do_GET passes the server's real store,
    so live percentages/volume only ever reach the on-disk history for
    actual requests, never for a caller that didn't ask for it.
    """
    with ts._cache_lock:
        if ts._last_result is None:
            now = ts.time.monotonic()
            if not ts._snapshot_refreshing and (ts._last_computed == 0.0 or now - ts._last_computed > ts.RECOMPUTE_EVERY_S):
                ts._snapshot_refreshing = True
                ts._start_usage_refresh(projects_dir, max_tracker_store, 'usage-total-first-scan')
            result = ts._startup_totals_placeholder(projects_dir)
            totals = ts._usage_totals_state_locked(have_result=False)
        else:
            if ts.time.monotonic() - ts._last_computed > ts.RECOMPUTE_EVERY_S and (not ts._snapshot_refreshing):
                ts._snapshot_refreshing = True
                ts._start_usage_refresh(projects_dir, max_tracker_store, 'usage-total-refresh')
            result = dict(ts._last_result)
            totals = ts._usage_totals_state_locked(have_result=True)
    current_ts = ts.time.time() if now_ts is None else now_ts
    usage_history = ts._get_usage_history() if history is None else history
    cache = ts._get_quota_cache() if quota_cache is None else quota_cache
    statusline_flags = {}
    claude = ts._merge_claude_plan_usage(ts._merge_claude_statusline(ts.get_limits() or {}, cache, current_ts, flags=statusline_flags), cache, current_ts)
    codex = ts._read_codex_limits()
    result.update(statusline_flags)
    session_pct = claude.get('sessionPct')
    session_reset_at = claude.get('sessionResetAt')
    session_reset_min = ts._reset_minutes(session_reset_at, current_ts)
    session_live = claude.get('sessionLive', True) is True
    if not session_live:
        session_pct = None
    if session_pct is None or session_reset_min is None:
        session_pct = None
        session_reset_at = None
        session_reset_min = None
    session_record = None
    session_from_cache = False
    if session_pct is not None:
        cached_session = cache.latest('claude', 'general_session', now=current_ts)
        reset_int = int(session_reset_at)
        if cached_session is not None and cached_session.reset_at > reset_int:
            session_pct = round(float(cached_session.pct), 1)
            session_reset_at = cached_session.reset_at
            session_reset_min = ts._reset_minutes(session_reset_at, current_ts)
            session_from_cache = True
        elif cached_session is not None and cached_session.reset_at == reset_int and (cached_session.pct >= session_pct):
            session_from_cache = cached_session.pct > session_pct
            session_pct = round(float(cached_session.pct), 1)
        else:
            session_record = ts.CachedQuota(provider='claude', scope='general_session', identity=ts._quota_identity('claude', 'general_session'), pct=float(session_pct), reset_at=reset_int, observed_at=int(current_ts), label=None)
    result['claudeSessionPct'] = session_pct
    result['claudeSessionResetMin'] = session_reset_min
    if max_tracker_store is not None and session_pct is not None and (not session_from_cache):
        max_tracker_store.observe_quota('claude', ts.MAX_TRACKER_CLAUDE_SESSION_MINUTES, session_pct, current_ts)
        ts._mark_max_tracker_dirty(max_tracker_store)
    claude_week = ts._resolve_weekly_quota(claude, 'claude', 'general_weekly', 'week', cache, current_ts)
    claude_model = ts._resolve_weekly_quota(claude, 'claude', 'model_weekly', 'model', cache, current_ts, label_key='modelLabel')
    codex_week = ts._resolve_weekly_quota(codex, 'codex', 'general_weekly', 'codexWeek', cache, current_ts)
    ts._persist_quota_records_async(cache, (session_record, claude_week['cache_record'], claude_model['cache_record'], codex_week['cache_record']))
    result['claudeWeekPct'] = claude_week['pct']
    result['claudeWeekResetMin'] = ts._reset_minutes(claude_week['reset_at'], current_ts)
    result['claudeWeekObservedAt'] = claude_week.get('observed_at')
    result['claudeWeekStale'] = bool(claude_week['pct'] is not None and claude_week['stale'])
    if max_tracker_store is not None and claude_week['live']:
        max_tracker_store.observe_quota('claude', ts.MAX_TRACKER_CLAUDE_WEEK_MINUTES, claude_week['pct'], claude_week['cache_record'].observed_at)
        ts._mark_max_tracker_dirty(max_tracker_store)
    result['claudeModelWeekPct'] = claude_model['pct']
    result['claudeModelWeekResetMin'] = ts._reset_minutes(claude_model['reset_at'], current_ts)
    result['claudeModelWeekObservedAt'] = claude_model.get('observed_at')
    result['claudeModelWeekLabel'] = claude_model['label']
    result['claudeModelWeekStale'] = bool(claude_model['pct'] is not None and claude_model['stale'])
    result['codexSessionPct'] = codex.get('codexSessionPct')
    result['codexSessionResetMin'] = codex.get('codexSessionResetMin')
    result['codexWeekPct'] = codex_week['pct']
    result['codexWeekResetMin'] = ts._reset_minutes(codex_week['reset_at'], current_ts)
    result['codexWeekObservedAt'] = codex_week.get('observed_at')
    result['codexWeekStale'] = bool(codex_week['pct'] is not None and codex_week['stale'])
    if max_tracker_store is not None:
        codex_session_pct = result['codexSessionPct']
        codex_session_window = codex.get('codexSessionWindowMinutes')
        if codex_session_pct is not None and ts._valid_window_minutes(codex_session_window):
            max_tracker_store.observe_quota('codex', codex_session_window, codex_session_pct, current_ts)
            ts._mark_max_tracker_dirty(max_tracker_store)
        codex_week_window = codex.get('codexWeekWindowMinutes')
        if codex_week['live'] and ts._valid_window_minutes(codex_week_window):
            max_tracker_store.observe_quota('codex', codex_week_window, codex_week['pct'], codex_week['cache_record'].observed_at)
            ts._mark_max_tracker_dirty(max_tracker_store)
    claude_session_reset = session_reset_at
    claude_week_reset = claude_week['reset_at']
    claude_model_reset = claude_model['reset_at']
    codex_week_reset = codex_week['reset_at']
    quota_samples = [(provider, window, pct, reset_at) for provider, window, pct, reset_at, is_live in (('claude', 'session', result['claudeSessionPct'], claude_session_reset, not session_from_cache), ('claude', 'week', result['claudeWeekPct'], claude_week_reset, claude_week['live']), ('claude', 'model_week', result['claudeModelWeekPct'], claude_model_reset, claude_model['live']), ('codex', 'week', result['codexWeekPct'], codex_week_reset, codex_week['live'])) if is_live and pct is not None and (reset_at is not None)]
    usage_history.record_many(quota_samples, at=current_ts)
    local_now = ts.datetime.fromtimestamp(current_ts).astimezone()
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    result['claudeWeekTodayDeltaPct'] = None if claude_week_reset is None else usage_history.delta_since('claude', 'week', day_start, claude_week_reset, now=current_ts)
    result['claudeModelWeekTodayDeltaPct'] = None if claude_model_reset is None else usage_history.delta_since('claude', 'model_week', day_start, claude_model_reset, now=current_ts)
    result['claudeSessionHourDeltaPct'] = None if claude_session_reset is None else usage_history.delta_since('claude', 'session', current_ts - 60 * 60, claude_session_reset, now=current_ts)
    result['codexWeekTodayDeltaPct'] = None if codex_week_reset is None else usage_history.delta_since('codex', 'week', day_start, codex_week_reset, now=current_ts)
    claude_forecast = ts.Forecast(state='unavailable') if claude_week_reset is None else usage_history.forecast('claude', 'week', claude_week_reset, now=current_ts)
    codex_forecast = ts.Forecast(state='unavailable') if codex_week_reset is None else usage_history.forecast('codex', 'week', codex_week_reset, now=current_ts)
    ts._add_forecast(result, 'claude', claude_forecast)
    ts._add_forecast(result, 'codex', codex_forecast)
    result['otaAvailableVersion'] = ts._ota_available_version()
    result['usageTotals'] = totals
    result['v'] = 2
    return result
