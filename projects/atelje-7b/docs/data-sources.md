# Data sources

Ateljé only reads. Nothing is written to any account. Every reading carries an observation time, and a source that
fails shows as "Last known" or "No reading", never as a made-up number.

## Subscription quotas

| Agent | Source |
|---|---|
| Claude Code, Codex | The local VibePulse tokenserver on `127.0.0.1:8737` (`/api/tokens`). Start it from the repository root with `python3 tools/tokenserver/tokenserver.py`. |
| Grok | Optional. If a helper `tools.epaper397.folio_host.grok` exists in your VibePulse checkout (`VIBEPULSE_REPO`) it supplies the team weekly percentage; otherwise the page shows "No reading". |
| Grok per-bot shares | An optional report file `grok-bot-shares.json` in `ATELJE_STATE_DIR` (format: see `fixtures/demo-grok-bot-shares.json`). Without it, the demo fixture is shown, labelled as demo data. |
| Codex "reply needed" | `/api/agent-status` on the same tokenserver. Only the provider name and the remaining lease are read. |

## Billing and usage services

Readers live in `host/billing_sources.py` and `host/hosting_sources.py`. Configure only the services you want,
through environment variables in the process that starts the bridge. Keep key values out of the repository,
shell history and the firmware image.

| Service | Variables | What is read |
|---|---|---|
| ElevenLabs | `ELEVENLABS_API_KEY` (key with *User: Read*) | Characters used, limit, remaining and the next reset |
| OpenRouter | `OPENROUTER_MANAGEMENT_KEY`, or `OPENPULSE_PORT` for a local OpenPulse instance | Purchased credits, usage and balance |
| Claude API | `ANTHROPIC_ADMIN_API_KEY` | This month's cost, from the Claude Console organization cost report |
| OpenAI API | `OPENAI_ADMIN_KEY` | This month's cost, from the organization costs endpoint |
| GitHub | `PANEL_GITHUB_TOKEN` plus `PANEL_GITHUB_USER` or `PANEL_GITHUB_ORG` | Actions minutes and net cost from the billing usage report |
| Vercel | `PANEL_VERCEL_TOKEN`, `PANEL_VERCEL_TEAM_ID`, optional `PANEL_VERCEL_TRANSFER_SKU` | Fast Data Transfer for the period |

Check a single source from `projects/atelje-7b/host`:

```sh
python billing_sources.py --providers elevenlabs openrouter
```

The output has status, metrics, unit and timestamps. An empty report is shown as an unknown value, not zero.
Some personal GitHub and Vercel accounts do not expose a billing report through the API. In that case the page
says what permission or plan is missing.

## Saved account observations and example amounts

* `ATELJE_STATE_DIR/service-observations.json` (optional, you create it): a manually recorded account snapshot per
  provider, shown as "Snapshot".
* `ATELJE_STATE_DIR/service-examples.json` (optional): if it contains `"enabled": true`, empty service tiles are
  filled with the example amounts in it, so you can preview a populated board. A real reading, even zero, always
  takes precedence. `fixtures/service-examples.json` shows the format and is used by `ATELJE_DEMO=1`.

## Refresh intervals

Local quotas about once a minute; ElevenLabs and OpenRouter every 5 minutes; GitHub and API costs every hour;
Vercel every 6 hours. A provider that answers with a rate limit has its next call delayed.
