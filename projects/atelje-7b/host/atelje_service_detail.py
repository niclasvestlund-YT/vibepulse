"""Desk-distance billing details for the 7B's six secondary service routes."""
from datetime import datetime, timezone

from PIL import Image

from atelje_surface import DAY_GRAY, DAY_INK, GRAY, INK, PAPER, WHITE, lettering
from service_panel import PROVIDERS
from usage import TZ, WORDMARKS, names, notes, putlogo, service_view, wordmark


SETUP = (
    ('Connect API billing', 'Add an OpenAI organization admin key to the Mac bridge.'),
    ('Connect API billing', 'Add a Claude Console organization admin key to the Mac bridge.'),
    ('Connect account credits', 'Connect OpenPulse or add an OpenRouter management key on the Mac.'),
    ('Connect Actions billing', 'Select the billing owner and add its GitHub token on the Mac.'),
    ('Connect team usage', 'Select the Vercel team and add its token to the Mac bridge.'),
    ('Connect ElevenLabs', 'Add an ElevenLabs API key with User Read access on the Mac.'),
)
ACCESS = (
    'Allow the Mac to read organization costs in OpenAI Platform.',
    'Allow the Mac to read organization costs in Claude Console.',
    'Allow the Mac to read account credits in OpenRouter.',
    'Allow the Mac to read Actions billing for the selected GitHub owner.',
    'Allow the Mac to read billing for the selected Vercel team.',
    'Check the ElevenLabs key and its User Read permission on the Mac.',
)


def missing_message(index, service):
    state = service.get('reason') or service.get('state', 'unconfigured')
    if state == 'unconfigured':
        return SETUP[index-3]
    if state == 'choose_one_scope':
        return ('Select a billing owner', 'Choose one GitHub account or organization on the Mac.') if index == 6 else (
            'Select a team', 'Set the Vercel team for the Mac bridge.')
    if state == 'user_read_required':
        return 'Enable User Read', 'In ElevenLabs API Keys, edit permissions for the key on your Mac.'
    if state in ('unauthorized', 'permission_required'):
        return ('Account access needed' if index in (5,8) else 'Billing access needed', ACCESS[index-3])
    if state in ('report_unavailable', 'billing_report_unavailable', 'plan_not_found', 'report_not_found'):
        return ('Report unavailable', 'Check the selected team’s plan in Vercel Usage.' if index == 7 else
                'Check the billing report for the selected account.')
    if state == 'rate_limited':
        return 'Refresh delayed', 'The service asked the Mac to wait before checking again.'
    if state == 'no_matching_usage_rows':
        return 'No matching entries', 'The billing report has no usage rows for this measure.'
    return 'Reading unavailable', 'The Mac has no confirmed usage figure for this service.'


def presentation(index, service):
    provider = PROVIDERS[index-3]
    label, value, details, status = service_view(provider, service)
    facts = dict((k,v) for k,v in details if v != '—')
    qualifier = ''
    if provider == 'openai_api':
        label = 'Monthly API spend'
    if provider == 'anthropic_api':
        label = 'Monthly API spend before credits'
        facts.pop('Before credits', None)
    if provider in ('openai_api','anthropic_api','vercel'):
        end = service.get('metrics', {}).get('period_end')
        if end:
            facts['Report through'] = datetime.fromtimestamp(end, timezone.utc).strftime('%d %b %H:%M UTC')
    if provider == 'vercel':
        gb = service.get('metrics', {}).get('transfer_gb')
        if isinstance(gb,(int,float)) and 0 < gb < 0.01:
            value = '<0.01 GB'
    if provider == 'elevenlabs' and 'Next reset' in facts:
        reset = service['metrics']['reset_at']
        facts['Next reset'] = datetime.fromtimestamp(reset, TZ).strftime('%d %b %H:%M %Z')
    if value == '—':
        for candidate in ('Credit balance','Credits left','Allowance','Purchased','Net cost'):
            if candidate in facts:
                qualifier = 'Total spend unavailable' if provider == 'openrouter' else label+' unavailable'
                label, value = candidate, facts.pop(candidate)
                break
    if value == '—':
        headline, explanation = missing_message(index, service)
        return label, headline, False, explanation, list(facts.items())
    if service.get('state') in ('stale','snapshot'):
        qualifier = ' · '.join(filter(None, (status, qualifier)))
    return label, value, True, qualifier, list(facts.items())


def render(t, index, service, light, header):
    """Use a global service index (3–8) and that provider's own normalized row."""
    background, ink, muted = (PAPER,DAY_INK,DAY_GRAY) if light else (INK,WHITE,GRAY)
    rule = '#c7bfb5' if light else '#514c47'
    page = Image.new('RGB', (1024,600), background)
    draw = header(page, '', snapshot=False, back='Home')
    if index in WORDMARKS:
        wordmark(page,index,30,10,268,46,light)
    else:
        putlogo(page,index,30,12,43,light)
        lettering(draw,(89,15),names[index],34,ink,'demi')
    draw.line((27,70,997,70),fill=rule)

    label, value, numeric, explanation, facts = presentation(index,service)
    lettering(draw,(39,113),label,37,ink,'serif',width=945)
    lettering(draw,(34,291),value,127 if numeric else 82,ink,'demi','ls',950)
    if explanation:
        lettering(draw,(40,324),explanation,26 if numeric else 30,muted,width=941)

    if facts:
        draw.line((40,389,984,389),fill=rule)
        cell = 944 / len(facts)
        for i,(title,detail) in enumerate(facts):
            x = 40 + round(cell*i)
            if i:
                draw.line((x-11,414,x-11,508),fill=rule)
                x += 10
            width = round(cell)-37
            lettering(draw,(x,414),title,24,muted,width=width)
            lettering(draw,(x,493),detail,47,ink,'demi','ls',width)

    if service.get('state') == 'example':
        return page
    draw.line((40,542,984,542),fill=rule)
    source = service.get('source') or notes[index-3]
    lettering(draw,(40,580),source,21,muted,anchor='ls',width=530)
    observed = service.get('observed_at')
    checked = service.get('checked_at') or service.get('fetched_at')
    if observed or checked:
        when = datetime.fromtimestamp(observed or checked, TZ).strftime('%d %b %H:%M %Z')
        lettering(draw,(984,580),('Read  ' if observed else 'Checked  ')+when,21,muted,anchor='rs',width=410)
    return page
