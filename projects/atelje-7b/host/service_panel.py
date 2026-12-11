"""Read-only billing snapshots for the board's six service pages."""
import json
import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from paths import DEMO, FIXTURES, STATE

WORK = STATE
OBSERVATIONS = FIXTURES / 'demo-service-observations.json' if DEMO else STATE / 'service-observations.json'
EXAMPLES = FIXTURES / 'service-examples.json' if DEMO else STATE / 'service-examples.json'
_live = {}
PROVIDERS = ('openai_api', 'anthropic_api', 'openrouter', 'github', 'vercel', 'elevenlabs')
INTERVAL = dict(zip(PROVIDERS, (3600, 3600, 300, 3600, 21600, 300), strict=False))
REPORT_STATUS = {'permission_required': 'permission_required',
                 'billing_report_unavailable': 'report_unavailable',
                 'account_snapshot':'snapshot', 'user_read_required':'user_read_required'}

def current_services():
    """Load public readings only. The first boot includes the checked account results."""
    rows = {}
    try:
        for name, item in json.loads(OBSERVATIONS.read_text()).items():
            state = REPORT_STATUS.get(item['status'])
            if state is None:continue
            checked = datetime.fromisoformat(item['checked_at']).timestamp()
            rows[name] = {'state':state, 'metrics':item.get('metrics',{}), 'checked_at':checked}
            if name in ('openrouter','elevenlabs'):rows[name]['source']=item['source']
            if state=='snapshot':rows[name]['observed_at']=checked
    except (OSError, ValueError, KeyError):
        pass
    for name,record in _live.copy().items():
        if name in rows and record.get('state')=='unconfigured' and not record.get('reason'):continue
        rows[name]=dict(record)
    for name in PROVIDERS:
        row = rows.setdefault(name, {'state':'unconfigured', 'metrics':{}})
        fetched = row.get('fetched_at')
        if row.get('state')=='fresh' and fetched and time.time()-fetched>2*INTERVAL[name]:
            row['state']='stale'
    return rows


def display_services(readings, as_of, settings_path=EXAMPLES):
    """Fill empty presentation slots without changing collector state or account history."""
    try:
        settings = json.loads(settings_path.read_text())
    except (OSError, ValueError):
        return readings
    if not isinstance(settings, dict) or settings.get('enabled') is not True:
        return readings

    fields = {'openai_api': ('spend',), 'anthropic_api': ('spend',),
              'github': ('used_minutes', 'net_cost_usd'), 'vercel': ('transfer_gb',),
              'elevenlabs': ('used', 'limit')}
    month = datetime.fromtimestamp(as_of, timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    display = dict(readings)
    for provider, names in fields.items():
        actual = readings.get(provider, {}).get('metrics', {})
        # A genuine zero, balance-only reading or saved account amount takes precedence.
        if any(type(value) in (int, float) and math.isfinite(value) for key, value in actual.items()
               if key not in ('period_start', 'period_end', 'reset_at')):
            continue
        example = settings.get(provider)
        if not isinstance(example, dict):
            continue
        if not all(type(example.get(key)) in (int, float) and math.isfinite(example[key])
                   and example[key] >= 0 for key in names):
            continue
        metrics = {key: example[key] for key in names}
        if provider == 'elevenlabs':
            if metrics['used'] > metrics['limit']:
                continue
            metrics['remaining'] = metrics['limit'] - metrics['used']
            metrics['reset_at'] = (month + timedelta(days=32)).replace(day=1).timestamp()
        else:
            metrics['period_start'] = month.timestamp()
        display[provider] = {'state': 'example', 'metrics': metrics}
    return display

def refresh_one(name):
    if name in ('github','vercel'):
        from hosting_sources import collect_hosting
        return collect_hosting(name)
    from billing_sources import collect
    return collect(providers=[name])[name]

def refresh_services():
    if DEMO:
        return  # demo mode shows only the made-up fixtures, never account data
    rows = current_services()
    due = {name:0 for name in PROVIDERS}
    with ThreadPoolExecutor(max_workers=len(PROVIDERS)) as pool:
        while True:
            now = time.monotonic()
            futures = {name:pool.submit(refresh_one,name) for name in PROVIDERS if due[name]<=now}
            for name,future in futures.items():
                due[name]=now+INTERVAL[name]
                try:
                    row=future.result()
                    old=rows[name]
                    retry=row.get('retry_after_s')
                    if retry:due[name]=max(due[name],now+retry)
                    if (row.get('state') in ('rate_limited','unavailable') and old.get('observed_at')
                            and old.get('scope')==row.get('scope') and not row.get('reason') in
                            ('no_matching_usage_rows','plan_not_found','billing_report_unavailable','report_not_found')):
                        row={**old,'state':'stale','checked_at':int(time.time())}
                    rows[name]=row
                    _live[name]=row
                except Exception as exc:
                    logging.warning('%s billing reader: %s',name,type(exc).__name__)
            time.sleep(15)
