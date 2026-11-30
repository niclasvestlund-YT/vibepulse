# Setting up VibePulse — a runbook for coding agents

For the 1.91 Touch AMOLED development port, use [its board-specific guide](waveshare-191-touch.md) for firmware, phone Wi-Fi setup and verification.

You are most likely here because someone handed you this repo and said
"set this up for me". This file is the procedure: do the steps in order and
verify each one before moving on. Everything here is English; much of the
deeper documentation is Swedish, which is fine to read as-is.

Work through **Preflight** first — half of all setup failures are decided
there.

For installation scope, use the [Vibe Labs catalogue](labs/README.md): it
separates the quota/activity base from optional analytics, integrations and
future experiments. New installs using the sample configuration start with
the base. Add existing display features under SETTINGS → LABS, then restart
the panel; configure their computer data sources first. Add interactions,
relays or GitHub only when the user chooses them. Keep an existing
`secrets.h` when upgrading so its initial display choices are preserved.

For a Windows host, keep
[Windows host setup and recovery](windows-setup.md) open beside this hardware
runbook. It covers the standalone Codex CLI, Task Scheduler, Private firewall,
startup health, lifecycle proof, and the exact public evidence boundary.

## OpenRouter-only setup takes a separate path

If the user wants only OpenRouter, use the [OpenRouter-only installation guide](openpulse/README.md#install-for-openrouter-only)
in the `main` source-build preview. Do not require Claude/Codex accounts,
install their tokenserver, or follow the default 2.16 build commands below for
the round 1.75. OpenRouter needs its own Mac Keychain connection, LAN service
and explicitly enabled preview firmware. There is no automatic OpenPulse
service startup or relay in this preview. Preserve any existing VibePulse
installation and confirm the exact board before any user-authorized flash.

## What is not part of this repo

`AGENTS.md`, `README.sv.md` and some code comments refer to things the
maintainer has locally and you almost certainly do not have. None of them
are required, and the build gates on their absence:

| Reference | What to do |
|---|---|
| `~/Solelkollen/components`, `~/Buddy/components` | Ignore. These are separate products in their own repos. Absent → the build prints `saknas` and builds VibePulse only. Expected, and what you want. |
| The `Solceller` repo, `docs/roadmap-hyllskarmen.md`, "P-numbers" | Ignore. Project history you cannot open. |
| `spec/*.yaml` hardware registries | Read, never edit. They are validated evidence with their own tests. |

## Rules you must not break

- **Never flash the board without the user explicitly telling you to.** A
  build is free; writing firmware to their hardware is not. Ask, then flash.
- **Never invent numbers.** Missing data renders as dashes, everywhere. If
  you touch UI code, keep that property.
- **Don't promote anything to "physically verified"** in `spec/` — that
  requires the user looking at the actual panel.
- For any UI/visual change, read `.claude/skills/iterating-esp32-amoled-ui/SKILL.md`
  first. Setup work (this file) does not need it.

## Preflight

Confirm all five before touching anything. Ask the user for anything you
cannot determine yourself.

1. **macOS or Windows?** Both serve data. On Windows the Claude token comes
   from `%USERPROFILE%\.claude\.credentials.json` instead of the keychain,
   and state lives under `%LOCALAPPDATA%\VibePulse\`. The supplied
   `install-windows-task.ps1` adds autostart through Task Scheduler; its
   bounded diagnostic log lives at
   `%LOCALAPPDATA%\VibePulse\Logs\torget-tokenserver.log`. On Linux
   the firmware still builds and the simulator still runs, but the service
   finds no Claude token at all — there is no keychain and the credential
   file is read only on Windows
   ([#2](https://github.com/niclasvestlund-YT/vibepulse/issues/2)).
2. **Which exact board and revision?** The default is Waveshare 2.16.
   **2.41 V2 / Rev2.0** requires the explicit `waveshare_241_v2` profile and
   [its build/backup/flash guide](waveshare-241-v2.md), replacing Steps 2–3
   below. **1.91 Touch** requires `waveshare_191_touch` and
   [its own backup/build/flash guide](waveshare-191-touch.md), also replacing
   Steps 2–3. V1 of the 2.41 is not supported. Do not infer the model from USB chip identity.
   No board → skip to [Simulator only](#simulator-only-no-board).
3. **Is their WiFi 2.4 GHz?** The ESP32-S3 cannot see 5 GHz at all. This is
   the single most common "it won't connect" cause. Ask; don't assume.
4. **ESP-IDF 5.5 installed?** `idf.py --version`. If missing, point them at
   the [install guide](https://docs.espressif.com/projects/esp-idf/en/stable/esp32s3/get-started/index.html);
   it is a large download, so let them start it before you continue.
5. **Python 3.11+?** `python3 --version`. Needed for the tokenserver.

## Step 1 — secrets.h

```sh
test -f secrets.h || cp secrets.h.example secrets.h
```

Then edit `secrets.h`. Two separate things must be right:

- `TG_WIFI_SSID` / `TG_WIFI_PASS` — optional compiled 2.4 GHz fallback.
  Both may stay empty: the panel opens local phone provisioning after about
  90 seconds, or via SETTINGS → WIFI (KEY3 on 2.16, BOOT on 2.41 V2 or 1.91 Touch).
  Learned networks live in that panel's NVS, not automatically in a Mac's
  header. Missing credentials are not proof of an open network. See
  [wifi.md](wifi.md); never ask users to paste passwords into public logs.
- **Replace `DIN-MAC` in `TK_VIBEPULSE_BASE_URL`** with a reachable fallback.
  On macOS, use the Mac's Bonjour name. On Windows, use an active LAN IPv4
  address and reserve it in the router. Current firmware first discovers
  `_vibepulse._tcp.local`; the compiled URL remains the fail-closed path when
  multicast or the optional host advertiser is unavailable.

Those `#define`s ship active on purpose, with an obvious placeholder. Do not
comment them out or delete them: `components/app_tokens/net.c` guards every
fetch behind `#ifdef TK_TOKENS_URL`, so an undefined URL compiles the fetch
out entirely and the firmware then compiles cleanly, boots cleanly, connects
to WiFi cleanly — and shows dashes forever, with no error anywhere to tell
you why. A wrong hostname at least shows up in the serial log.

On macOS, use the Bonjour name instead of a raw IP so the same binary works at
home and on a phone hotspot:

```sh
scutil --get LocalHostName     # e.g. "Niclas-MacBook" -> Niclas-MacBook.local
```

Install the optional discovery advertiser in the tokenserver's exact Python
environment on every Mac/PC that may serve the panel:

```sh
python3 -m pip install -r requirements-discovery.txt
```

Without it, the tokenserver remains stdlib-only and the compiled URL behaves
exactly as before. With it, several computers may advertise simultaneously;
the panel pins one healthy origin and changes only after failure. On Windows,
`ipconfig` plus a DHCP reservation still makes the compiled fallback durable.

**Verify:** either configure a Wi-Fi fallback or plan local phone provisioning.
There must be no `DIN-MAC` placeholder left in the URL:

```sh
grep -q '://DIN-MAC' secrets.h && echo "PLACEHOLDER STILL THERE" || echo "host set"
```

It must print `host set`. The match is anchored to `://` on purpose:
`secrets.h.example` also says `DIN-MAC` in the comment that tells you to
replace it, and that comment is meant to survive the edit, so an unanchored
grep cried wolf on every correct setup (issue #64). The define itself spans
two lines, which is why the anchor is the URL and not `#define`. If the
placeholder is still there,
the board's fallback will name a host that does not exist. Discovery may still
find an advertising service, but a release must not depend on hiding a broken
fallback. On macOS, replace a raw IP with the Bonjour name. On Windows,
document the DHCP reservation that keeps the fallback IPv4 stable. A stale
compiled address cost an entire evening of network debugging before anyone read the URL
(`docs/lessons.md` 2026-08-17).

For phone provisioning, the user enters the password locally in the portal.
Do not guess credentials, and do not commit `secrets.h` — it is gitignored,
keep it that way.

## Step 2 — build

These default commands are for **2.16**. For **2.41 V2** follow
[the V2 guide](waveshare-241-v2.md#3-build-the-exact-board-profile) using
`build-241` and a separate SDK config. For **1.91 Touch**, follow
[its build guide](waveshare-191-touch.md#build-and-test-the-board) using
`build-191` and `sdkconfig.191`. Use the same build directory when
flashing; never switch to an older default `build/` image.

```sh
. ~/esp/esp-idf/export.sh      # their install path may differ
idf.py set-target esp32s3
idf.py build
```

**Verify:** the build ends with a `torget.bin` size/partition summary and no
error (the CMake project is `torget`, the platform; VibePulse is an app
inside it). Status lines saying `Solelkollen saknas` and `~/Buddy saknas`
are expected on a fresh clone — that is the build telling you it found none
of the maintainer's companion apps, which is exactly what you want.

## Step 3 — flash (only with the user's go-ahead)

Ask first. Then:

```sh
idf.py -p /dev/cu.usbmodem101 flash    # confirm the real port first
```

On macOS, find the port with `ls /dev/cu.usbmodem*`. On Windows, use the
board's `COM` port instead, for example `idf.py -p COM5 flash`, after
confirming it in Device Manager or the ESP-IDF terminal. Two hardware facts
decide whether this works, both learned the hard way:

- **Flash in download mode, with the panel dark.** Hold **BOOT**, tap
  **RESET**, release **BOOT**. The board re-enumerates as a ROM device.
- **A computer USB port often cannot power the running firmware.** The AMOLED
  panel's current draw makes the board bounce off the bus or hang. This looks
  exactly like a bad cable and is not one. After flashing, run the screen from
  its own USB power supply.

**Verify:** the flash log says `Hash of data verified`, then the panel lights
up after reset.

## Step 4 — tokenserver

The core local service is pure stdlib, with nothing to install. The optional
encrypted interaction/status relay adds the pinned dependency in
`requirements-interaction-relay.txt`; install it only when enabling that
relay.

For a LAN panel on macOS, enter the panel address from the router’s DHCP leases.
A host-only test can use the command without network flags. On Windows use
[the PowerShell instructions](windows-setup.md).

```sh
read -r VIBEPULSE_PANEL_IP
export VIBEPULSE_PANEL_IP
python3 tools/tokenserver/tokenserver.py --bind 0.0.0.0 --allow-panel "$VIBEPULSE_PANEL_IP"
```

The computer must be on for the panel to receive fresh data. On the same LAN,
the panel talks directly to it. On WiFi with client isolation, the optional
numbers relay can still carry quota data as long as this service is running;
it does not publish agent activity or Needs You prompts.

**Verify**, from the same computer:

```sh
curl -s localhost:8737/ | python3 -m json.tool
```

For the default Claude source, check `claudeStatusline` and the per-window stale
flags in `/api/tokens`. Follow the statusLine setup below on macOS.
`claudeProbe: disabled` and `claudeCredential.status: not_required` are
expected. Credential diagnostics in the following table apply when the
operator explicitly starts the service with `--claude-oauth-probe`.

| Optional OAuth probe | Meaning | What to do |
|---|---|---|
| `not_run` | Probe has not fired yet | Normally clears itself within seconds: the startup warmup calls `get_snapshot()`, which calls `get_limits()`, which starts the probe. If it persists, look for `the first scan produced no result` or `usage recompute crashed` in the server log — the warmup failed and the first `/api/tokens` request warms it instead, so make one. 240 s (`LIMITS_EVERY_S`) is the gap between *completed* probes, not a wait for the first |
| `no_claude_oauth_token` | No Claude Desktop / Claude Code token found (on Windows: no `.credentials.json`) | Have them sign in to Claude Code on this computer |
| `no_claude_oauth_token: keychain_no_entry` | macOS: the keychain has no `Claude Code-credentials` item for this account | Have them sign in to Claude Code on this computer |
| `no_claude_oauth_token: keychain_denied_or_locked (exit N)` | macOS: `security` was refused — the keychain prompt got **Deny**, or the keychain is locked | Restart the service and click **Always Allow** on the prompt (README, keychain step); unlock the login keychain if it is locked |
| `no_claude_oauth_token: keychain_timeout` | macOS: the keychain prompt sat unanswered for 10 s | Same as above; the service asks again on its next local check (15 s) |
| `no_claude_oauth_token: keychain_security_missing` / `keychain_malformed` / `keychain_entry_without_token` | macOS: the `security` tool is missing, or the item is not the JSON record `/login` writes | Sign in to Claude Code again so it rewrites the item; a missing `security` binary is a broken macOS install |
| `token_expired_…` | Token found but expired; Claude may still say logged in because login state and the exported usage credential are different | The service rechecks locally every 15 s. `claudeLocalUsage: fresh_applied` can keep the general week live; for Fable, start a **new Claude Code CLI turn** and send one short message so Claude's supported client refreshes Keychain |
| `usage_http_401` / `usage_http_403` | Every token source rejected (on macOS the probe tries Claude Desktop's process token, then the keychain, and falls back automatically; on Windows there is only `%USERPROFILE%\.claude\.credentials.json`) | Re-authenticate in Claude Code |
| `usage_http_200 + no_mapped_limits` | Authenticated, but nothing in the usage response mapped (a `; fallback_…` suffix records the header-probe outcome) | Plan may not expose limits; Codex half still works |
| `usage_request_failed: …` | Network/DNS failure from the computer | Check the computer's own connectivity |
| `usage_http_429 + backoff_until_HH:MM` | Rate-limited by the API; the probe rests until the shown time | Wait — it retries by itself |
| `probe_crashed: <Type>` | The probe itself hit a bug (crash before it could classify the failure) | Read `~/Library/Logs/torget-tokenserver.log` on macOS or `%LOCALAPPDATA%\VibePulse\Logs\torget-tokenserver.log` on Windows; worth filing |

Codex is read separately from its local app-server, so a bad `claudeProbe`
never explains missing Codex numbers, and vice versa.

Also read `claudeCredential` on the same `GET /` response. It contains only a
safe status and whole minutes remaining—never either OAuth token. `expiring`
starts 30 minutes before failure; `expired` is actionable even when
`claude auth status` still says logged in. `python3 tools/vibepulse_setup.py
doctor`, Codex `SessionStart`, and `python3 tools/tokenserver/smoke.py` all
consume this guard. Do not confuse it with the active source outcome: if
`claudeProbe` is `usage_http_200 + ok` and the relevant `/api/tokens` stale
flag is false, current quota is live while the expired saved credential is a
future recovery risk. Start a new Claude Code CLI turn to refresh that saved
fallback. The service notices locally within 15 seconds; it does not need a
restart, call an undocumented refresh endpoint, or mutate the refresh token.

### Optional: let Claude Code's statusLine feed the quota (recommended)

Claude Code hands its `statusLine` command a JSON document on every
assistant message, and that document carries the account's session (5 h)
and weekly rate-limit windows -- the same two numbers the probe above
fetches from the rate-limited OAuth endpoint. The bridge keeps only those
windows and the Claude Code version, and runs the status line the user had
before with the same stdin, so nothing visible changes in Claude Code.
Design: [the statusLine spec](superpowers/specs/2026-09-10-vibepulse-statusline-quota-source-design.md);
this is its single-account slice.

Before installing, confirm with the user that **Claude Code and the
tokenserver use the same Claude account on this computer** -- the bridge
cannot tell accounts apart, so a second account's status line would be
shown as this one's quota. The command refuses without that consent:

```sh
python3 tools/vibepulse_setup.py statusline install --yes-single-account
```

Run it from the same interpreter the tokenserver uses (the venv, where one
exists): the generated launcher bakes that interpreter's path in. It edits
`~/.claude/settings.json` (or `$CLAUDE_CONFIG_DIR/settings.json`) with
strict JSON, keeps every other key and every sibling of `statusLine`, and
records the previous command in `claude-statusline-bridge.json` in the
state directory so `statusline uninstall` restores it. macOS only for now;
on Windows and Linux the command refuses (open question 4 in the spec,
and Linux is not a supported host).

**Verify:**

```sh
python3 tools/vibepulse_setup.py statusline status
```

| Line | Meaning | What to do |
|---|---|---|
| `WAIT statusLine bridge: installed, no sample yet` | Nothing has spoken yet | Claude Code binds the statusLine command at session start, so a session that was already open never runs the bridge: restart Claude Code, then finish one turn. Until a payload carries `rate_limits`, the bridge leaves only `claude-statusline-quota.lock` in the state directory -- that file is the proof it ran |
| `PASS statusLine bridge: fresh sample N s ago, Claude Code X.Y.Z` | Feeding | Nothing; `GET /` now shows `claudeStatusline.status: fresh` and, once both windows are covered, `bridged: true` with `claudeProbeIntervalS` at 1800 |
| `VARN statusLine bridge: last sample N min ago` | No Claude Code session has spoken for over 15 minutes | Normal when idle; the stored windows still hold as a floor until they reset, and the probe runs at full cadence until one does |
| `FIX statusLine bridge: … no longer points at the launcher` | Something else rewrote `statusLine.command` | `statusline install --yes-single-account` again, or `statusline uninstall` to forget the bridge |
| `FIX statusLine bridge: launcher missing` / `interpreter … is gone` | The state directory or the venv was removed | `statusline install --yes-single-account` again |

`doctor` prints the same line, and `smoke.py` mirrors it from `GET /`.
The tokenserver arbitrates each window against the probe (the later reset
wins; within one window the higher figure wins, because usage only
accumulates, so a stored window is a floor until it resets), judges
freshness per window, slows the probe only while both windows are fresh,
and never touches the model week. The panel wire
contract is unchanged.

Plugin `0.1.7` also performs a read-only startup classification from fixed
loopback endpoints. `PROVIDER DATA STALE` means investigate Claude/Codex;
`DEVICE PATH STALE` means provider data is already fresh and the next checks
are panel power, network, discovery, and firmware; `SERVICE VERSION DRIFT`
means the installed plugin and live tokenserver are from different checkout
generations. `SERVER UNAVAILABLE` means the local service did not answer the
sub-second probe. The hook never restarts a service, refreshes a credential,
or treats its own timeout as approval. Run doctor plus smoke for the detailed
evidence, then start a new Codex task after an explicit repair.

Then check the endpoints the screen polls:

```sh
curl -s localhost:8737/api/tokens
curl -s localhost:8737/api/agent-status
curl -s localhost:8737/api/max-tracker
```

Optional plan badges: `--claude-plan {pro,max5x,max20x}`, `--codex-plan
{plus,pro}`. Cosmetic labels only, never used in any percentage maths.

For autostart on login, see [../tools/tokenserver/README.md](../tools/tokenserver/README.md).
Treat the launchd plist, Codex plugin, MCP registration, and marketplace as four
separate absolute-path integrations: setup being enabled is not enough. They
must resolve to one clean, durable checkout. On macOS, stop the foreground server, then run
`python3 tools/vibepulse_macos_service.py install` from the same shell.
Run `validate` to check the installed configuration. The
installer reloads with `bootout` + `bootstrap`; then run doctor and smoke
against the configured port and start a new Codex task. The smoke result must identify the expected live
revision and source fingerprint; old log warnings are not new failures unless
their timestamps are after the reload.
Windows installers should follow the complete
[Windows host runbook](windows-setup.md), not copy a Task Scheduler command in
isolation.

## Step 5 — end-to-end

Allow two panel polls. On the host, check `interactions.panel.status` in
`GET /` for `ready`, then confirm a fresh reading on glass. If localhost
works but panel contact stays `waiting`, compare the panel’s current DHCP
address with the installed allowlist and check the host firewall. A manual
loopback-only launch can pass the localhost check while the panel is offline.

## Needs You — answer Claude or Codex from the panel (optional)

This turns the panel from a monitor into an input device. It is all off by
default. Installing the Codex plugin does not enable Codex interactions, and
enabling one provider does not enable the other, the numbers relay, the
encrypted interaction relay, or GitHub.

The computer must be awake and running the tokenserver. Direct answers use the
LAN. The separate encrypted interaction relay can work across unrelated
internet Wi-Fi using outbound HTTPS only; it remains default-off and is not
enabled by these steps or by installing the Codex plugin.

### 1. Pair the panel

One shared secret authenticates answers. Generate one value and put the same
value on the panel and computer; never paste the real value into an issue or
commit it:

```sh
python3 -c "import secrets; print(secrets.token_hex(32))"
```

- In the gitignored `secrets.h`, set
  `#define TK_VIBEPULSE_DEVICE_KEY "…64 hex…"`, then rebuild and flash only
  after the user approves Step 3. Without it, the sender is display-only.
- On the computer, write the value to `~/.vibepulse-device-key` and run
  `chmod 600 ~/.vibepulse-device-key`, or export `VIBEPULSE_DEVICE_KEY`.

### 2. Choose providers explicitly

Run the guided setup from the repo root:

```sh
python3 tools/vibepulse_setup.py install
```

Choose `off`, `claude`, `codex`, or `both`. Then choose whether bounded
question/command detail may reach the local panel; the safe default is no.
This saves the choices for the tokenserver and installs the optional Codex
adapter. The installer also gives the VibePulse MCP tool a bounded 130-second
deadline so Codex does not cancel the panel's 120-second answer window at its
shorter default. It does not start a cloud relay. A non-interactive install
with no provider choice leaves both providers off.

Useful lifecycle commands:

```sh
python3 tools/vibepulse_setup.py status
python3 tools/vibepulse_setup.py doctor
python3 tools/vibepulse_setup.py disable codex
python3 tools/vibepulse_setup.py uninstall codex
```

`disable codex` turns off only Codex. `uninstall codex` removes the VibePulse
Codex plugin/MCP and disables Codex; it preserves Claude, relay, GitHub,
device-key, and unrelated Codex settings. It does not delete the repository or
the shared device key.

To opt in to encrypted decisions across isolated Wi-Fi, first read the exact
privacy boundary in [interaction-relay.md](interaction-relay.md). Enable at
least one provider and detail above, install the pinned Python and Worker
dependencies, then run:

```sh
python3 -m pip install -r requirements-interaction-relay.txt
cd tools/interaction-relay && npm ci && npx wrangler login && cd ../..
python3 tools/vibepulse_setup.py relay install \
  --url https://vibepulse-interaction-relay.YOUR-SUBDOMAIN.workers.dev \
  --yes-e2e-cloud
python3 tools/vibepulse_setup.py relay status
python3 tools/vibepulse_setup.py relay doctor
```

The installer generates the mailbox and role credentials; it does not print
them or flash the board. Enable `TK_VIBEPULSE_INTERACTION_RELAY` separately in
`idf.py menuconfig`, rebuild, and ask before flashing. Restart a running
tokenserver after changing saved choices.

Disable traffic without deleting credentials, or remove only this relay:

```sh
python3 tools/vibepulse_setup.py relay disable
python3 tools/vibepulse_setup.py relay uninstall --keep-worker
python3 tools/vibepulse_setup.py relay uninstall --delete-worker
```

These commands preserve Claude/Codex provider choices, the Codex package,
GitHub, numbers relay, repository, and shared device key. Captive portals,
offline networks, and blocked Worker domains still fall back to the computer.

The service command remains plain:

```sh
python3 tools/tokenserver/tokenserver.py --bind 0.0.0.0 --allow-panel "$VIBEPULSE_PANEL_IP"
```

It loads the saved choices. Do not put provider or detail switches into a
launchd/Task Scheduler command, where they can go stale. `--interactions` is a
legacy alias for Claude only. Current installations should use the setup tool.

### 3. Review hooks instead of bypassing trust

Codex must be allowed to create interactive permission requests before a
permission card can reach VibePulse at all. Keep the user-controlled global
switches explicit in `~/.codex/config.toml`:

```toml
approval_policy = "on-request"
approvals_reviewer = "user"
sandbox_mode = "workspace-write"
```

`approval_policy = "never"` suppresses every approval prompt, and
`sandbox_mode = "danger-full-access"` removes the normal workspace boundary.
Either one produces the confusing failure this section exists to prevent: the
panel, bridge, plugin and MCP are all healthy, and **APPROVE / DENY** simply
never happens, because no permission event was ever created. `doctor` and the
Codex `SessionStart` health check both read these three names — and nothing
else in the file — so the state is reported rather than guessed at.

The VibePulse installer never edits these settings. They are global Codex
security controls that happen to gate this feature; changing them on a user's
behalf is not ours to do. After changing them yourself, fully restart Codex
before reviewing the hooks below.

For Codex, open Codex and run `/hooks`. Review the VibePulse `SessionStart` and
`PermissionRequest` command hooks and explicitly trust them. Then **Start a new
Codex task** so the newly trusted hooks, skill, and MCP tool are loaded. Run
`python3 tools/vibepulse_setup.py doctor` again; doctor reports the review
state but never bypasses it.

Codex permissions use a narrow safe-command tier. Only recognized read-only,
test, and build commands can offer **ALLOW ONCE**. Unknown commands, mutations,
secrets, truncated text, free-form questions, and questions without exactly
one explicit recommendation use the computer fallback. Timeout and silence
also return to the computer; nothing is approved by silence.

For an old Claude-only panel, `--legacy-claude-panel-v1` is available solely
as an explicit compatibility switch. **legacy Claude v1 is insecure** because
its verdict is not bound to provider and exact rendered view; it is off by
default and must never be used for Codex.

### 4. Add Claude hooks only if Claude was selected

Point Claude Code's hooks at the bridge on loopback (Claude Code blocks HTTP
hooks that resolve to the LAN, which is why the bridge splits loopback-in and
LAN-out). In Claude Code settings:

   ```json
   {
     "hooks": {
       "PreToolUse": [{
         "matcher": "AskUserQuestion",
         "hooks": [{
           "type": "http",
           "url": "http://127.0.0.1:8737/api/hook/question",
           "timeout": 120,
           "statusMessage": "Waiting for VibePulse…"
         }]
       }],
       "PermissionRequest": [{
         "matcher": ".*",
         "hooks": [{
           "type": "http",
           "url": "http://127.0.0.1:8737/api/hook/permission",
           "timeout": 120,
           "statusMessage": "Waiting for VibePulse…"
         }]
       }]
     }
   }
   ```

Claude Code can emit both hooks for one `AskUserQuestion`: the dedicated
question hook contains the choices the panel should show, while the broad
permission hook may repeat the same internal tool. VibePulse keeps the
dedicated question and immediately returns no decision for that duplicate
permission. This prevents a second generic `AskUserQuestion` card from
replacing or queueing behind the real question; every unrelated permission
still follows the normal approval path.

Fail-safe by design: a held hook that times out or is left alone renders no
decision, so Claude Code falls back to its normal terminal prompt. This is the
same computer fallback as Codex. A managed/enterprise `allowedHttpHookUrls`
policy can silently block HTTP hooks — if the panel never reacts, check that
first.

On the glass: a tap opens the decision; APPROVE / DENY / LEAVE IT answer it; on
the private screen a tap hands it to the terminal. KEY3 held ~1.5–3 s and
released is the panic — deny everything parked; the 3 s hold opens SETTINGS,
where UPDATE is the OTA window.

### Post-flash physical Codex smoke test

After a firmware flash or a VibePulse/Codex setup change, send one exact short
question through `mcp__vibepulse__ask`:

- header `Test`
- question `Ser du APPROVE?`
- `Ja` — description `APPROVE syns` — recommended
- `Nej` — description `APPROVE saknas`

A pass requires all of the following: the panel opens the question, shows the
recommended `Ja` card plus **APPROVE** and **LEAVE IT**, accepts the physical
tap on **APPROVE**, and the waiting call returns `status: answered`,
`option_index: 0`, `answer: Ja`. The non-recommended option stays on the
computer by design. `DENY` is used for readable permission cards, not as the
second button for a recommended question.

Silence, timeout, **LEAVE IT**, panel absence, computer fallback, or a private
**SOMETHING IS WAITING** screen without answer buttons is not a pass and never
means approval. Before flashing, record `git describe --tags --always --dirty` from
the exact build checkout and compare it with `otaAvailableVersion`; preview,
test, build, and flash from that same checkout. The full verified evidence and
recovery sequence is in
[the 2026-08-27 physical review](superpowers/reviews/2026-08-27-vibepulse-codex-physical-end-to-end.md).

## When it does not work

After the first USB flash, day-to-day updates go over the air — the full
workflow, consent model and troubleshooting live in [ota.md](ota.md).

**Reading the logs.** Every log the system writes, what a healthy one looks
like and the comb routine for odd behaviour are in
[observability.md](observability.md). The three you reach for first:

- `curl -s localhost:8737/ | python3 -m json.tool` — the tokenserver's own
  diagnostics (`rev`, `claudeProbe`, `claudeCredential`,
  `claudeStatusline`, `quotaRegressions`, discovery); the table under
  Step 4 reads `claudeProbe`.
- The tokenserver log: `~/Library/Logs/torget-tokenserver.log` on macOS,
  `%LOCALAPPDATA%\VibePulse\Logs\torget-tokenserver.log` on Windows. Lines
  are transitions, so a healthy week is a handful of them.
- The firmware's serial console, the only firmware log there is:
  `idf.py -p /dev/cu.usbmodem101 monitor` with the ESP-IDF environment
  sourced (Ctrl+] exits). Only over USB, and mind that a Mac USB port
  keeps the log valid while it starves the radio — see the last row below.

| Symptom | Cause | Fix |
|---|---|---|
| Screen boots, everything is dashes, forever | `DIN-MAC` never replaced in `secrets.h`, the Windows LAN IP changed, or the `TK_*` defines were removed | Set the reachable host (Bonjour on macOS; reserved LAN IPv4 on Windows), rebuild, reflash |
| Dashes, and the computer's URL is set | tokenserver not running, computer asleep, or firewall | Start it; check `curl localhost:8737/` |
| Dashes only for Claude, Codex fine (or vice versa) | That provider's source is unavailable | Check `claudeProbe`; the other half working is by design |
| Panel polls, bridge is green, but Codex never shows APPROVE / DENY | Codex has `approval_policy = "never"`, `approvals_reviewer = "auto_review"`, or `sandbox_mode = "danger-full-access"`, so no user permission event is created at all | Restore `on-request` / `user` / `workspace-write`, fully restart Codex, review `/hooks` in the interactive CLI, start a new task, then `python3 tools/vibepulse_setup.py doctor` |
| Never joins WiFi | Network is 5 GHz | 2.4 GHz only. iPhone hotspot: enable "Maximize Compatibility". The glass names the reason itself after 60 s |
| Moved to a new place; panel finds nothing | The new network was never taught to it | It raises `VibePulse-setup` after 90 s (or a 3 s KEY3 hold → WIFI). Run `tools/wifi-here.sh` on the Mac, or join the AP from a phone. Remembered afterwards — [docs/wifi.md](wifi.md) |
| `wifi-here.sh` cannot join the setup AP | The window is closed, or `TG_OTA_TOKEN` is missing so the password is random | Check the glass says WIFI SETUP; without a token run `TG_AP_PASS=<what the glass shows> tools/wifi-here.sh` |
| Panel joined the venue WiFi but still shows dashes | Client isolation, or a captive portal the panel cannot pass | Not fixable on the device. Use the phone hotspot instead |
| "This project has no OTA" / partitions.csv shows one factory partition | Reading a tree from before the OTA foundation (A/B slots + otadata + `components/torget_ota/`) | Check which branch/commit the checkout is on; read `partitions.csv` in THAT tree before concluding. OTA workflow: `tools/ota-flash.sh <ip>` + a 3 s KEY3 hold → UPDATE |
| **UPDATE READY** appears immediately after USB flash | The flashed image is older than the advertised OTA build, often because it came from another worktree | Compare the booted version, `git describe --tags --always --dirty`, and `otaAvailableVersion`; rebuild and flash from the intended checkout |
| A test question shows only **LEAVE IT** | The request has no single explicit recommendation | Use 2–3 short options and mark exactly one genuinely recommended option |
| **SOMETHING IS WAITING** appears with no answer buttons | The question failed the physical fit/privacy gate | Finish on the computer. For a diagnostic only, use the canonical short smoke test above |
| Letters become boxes in project/status text | The UI selected an uppercase-only font | Use `plex_ui_21` for mixed-case/localized text and verify with `RÄKSMÖRGÅS` |
| Panel shows stale quota / empty Fable weekly in the morning | The readable OAuth copy expired/rejected, or an upstream 429 penalty is active | Check `claudeProbe`, `claudeCredential`, `claudeLocalUsage`, and `/api/tokens` together. The named Fable/Opus pool requires a live OAuth source. Start a new Claude Code CLI turn, then allow the automatic 15-second local recheck; restart is not the first recovery step |
| Panel shows stale while powered from the computer USB port | The Mac port cannot feed WiFi TX bursts — fetches time out | Expected on Mac USB; run from wall power. Logs stay valid on Mac USB, data does not |
| Panel becomes stale again after initially working; host and relay are fresh and the panel still answers ping | Wi-Fi association survived while device-side application HTTP stopped | Current relay-configured firmware recycles Wi-Fi after 60 s, wakes the quota task, waits for a new IP before retrying, and restarts once after another 45 s without a real success. Cold boot stays disarmed to prevent outage loops. A recovered boot appears as `interactions.panel.httpStallRecoveryBoot: true` after confirmed polling, so wall-powered recovery remains observable without serial. Power-cycle older firmware, then update; do not call the incident fixed until recent direct polling and a second physical question pass beyond the stale window |
| Numbers stay fresh but questions from this computer never appear; several VibePulse computers share the LAN | LAN discovery can bind the panel to a different healthy tokenserver because DNS-SD result order is not host intent | Enable the end-to-end encrypted interaction relay on every participating host and in this panel's firmware. Direct LAN remains a fast path, but question delivery no longer depends on which Mac/PC answered discovery first |
| Local `/api/agent-status` shows the current Codex/Claude task, but the panel says **No active agent** | The panel lost/directly selected another LAN host and the independent live-status relay is off on the computer or in firmware | Check `vibepulse_setup.py relay status`. If the owner opts in, enable the end-to-end encrypted live-status relay on the host and `CONFIG_TK_VIBEPULSE_AGENT_STATUS_RELAY=y` in the panel firmware; do not confuse missing transport with an idle agent |
| OTA boots always show state 0xffffffff and the health gate always rests | `sdkconfig` generated before the rollback line landed in `sdkconfig.defaults` (defaults only apply on fresh generation) | `grep BOOTLOADER_APP_ROLLBACK sdkconfig` — set `=y`, rebuild, and USB-flash ONCE (the bootloader carries the logic; OTA never writes it) |
| No `/dev/cu.usbmodem*` or Windows `COM` port | Not in download mode | Hold BOOT, tap RESET, release BOOT |
| Flash starts then dies; board hangs | USB port cannot power the panel | Download mode to flash; own PSU to run |
| Numbers freeze and go stale | Service, LAN, or the panel's application HTTP path dropped | Last good values are kept deliberately. Run `doctor`; compare source freshness, recent panel polling, and physical glass before restarting anything |
| `./test/run.sh` refuses to start | Unpinned PyYAML/Pillow, or `cryptography` missing — the encrypted-interaction vectors are part of the host gate | See [Hardware knowledge](../README.md#hardware-knowledge) |

## Simulator only (no board)

The whole platform runs on the host against the real LVGL, fed by the
recorded fixtures in `sim-fixtures/` through the same parsers the board uses:

```sh
brew install sdl2 cmake ninja                      # Debian/Ubuntu: apt-get install libsdl2-dev cmake ninja-build
cmake -S sim -B sim/build -G Ninja && ninja -C sim/build
./sim/build/torget-sim
```

Keys: `[` / `]` change page, `S` cycles agent status, `M` cycles Max Tracker
fixtures, `T` re-feeds tokens, `L` opens the launcher. `K` is KEY3 — hold it
three seconds for SETTINGS — and `U` / `W` press the UPDATE and WIFI rows.
The full list lives in [README.md](../README.md#no-hardware-run-the-simulator).

For a non-interactive check — useful in CI or over SSH — this writes the full
480×480 capture matrix and exits non-zero if any frame fails:

```sh
TORGET_CAPTURE_DIR=/tmp/caps ./sim/build/torget-sim --vibepulse-static-qa
```

For 2.41 V2, `tools/preview-ui.sh vibepulse waveshare_241_v2` builds a separate
simulator and validates its complete capture set at 600 × 450.
For 1.91 Touch, use `tools/preview-ui.sh vibepulse waveshare_191_touch` for
native 536 × 240 captures.

## Changing things afterwards

Run the host gate before you hand anything back. It needs pinned versions,
so use the venv:

```sh
python3.12 -m venv .venv && . .venv/bin/activate
python -m pip install -r requirements-dev.txt \
  -r requirements-interaction-relay.txt
./test/run.sh
```

It runs the C core tests, the Python suites, and exact-raster landmark checks
that rebuild the simulator and compare real captures. No ESP-IDF needed.

Architecture, the app contract, and the full list of hardware traps are in
[../README.sv.md](../README.sv.md) (Swedish) and `spec/`.
