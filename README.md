# hermes-autonomous

A proactive companion plugin for Hermes Agent: it gathers cross-channel direct-message context, tracks open follow-ups, wakes a reviewer via a read-only cron monitor, and delivers intent notes into the canonical main-session `Bot Chat` in your assistant's own voice.

Licensed under the MIT License (see `LICENSE`). Originally inspired by and forked from [xiaok/hermes-autonomous](https://github.com/xiaok/hermes-autonomous); upstream copyright (c) 2026 xiaok is retained.

## Features

- **Multi-channel intake → unified `Bot Chat` delivery**: strips gateway/OOB wrappers from WeChat/QQ/local DM messages, deduplicates mirrored text, and delivers intent notes to the canonical main session via `bots.live_delivery` (FIFO, deduplicated by `delivery_id`, receipt reconciliation). Optional `deliver_via="push"` falls back to `hermes send`.
- **Reminder echo follow-ups capped at 1 check-in with reply auto-close**: cron reminder fires become `echo` items that start with `sends=1` and get at most one plugin follow-up (`max_checks` auto-close); owner replies close via `accepted`. Plugin echo echoes (`botchat:` receipts) are protected from false `already_covered` self-closure.
- **Optional mood switch affecting tone & walk interest only**: `mood` is off by default. When enabled, it only nudges tone hints and walk interest—never blocks `utility`/`echo` business and never exposes numeric scores to the owner.
- **Spontaneous probabilistic read-only walks with share now or in 1–2 days**: `outing` is off by default. Deterministic salted day plans open non-check-in windows; read-only web exploration brings back at most one real finding, shared once (`notice`) immediately or in 1–2 days, with 3-day expiry and a daily share cap.

## Architecture

```
weixin / qqbot / local DMs ──┐
system cron reminder fires ──┼─► read-only state.db intake ──► followups.db board
                             │                                    ▲          │
cron every 15 min            │                                    │          ▼
   ├─ followup-wake.py ───────┼─► monitor hash: quiet | work <fp16> b<30-min bucket>
   │        (100% read-only, 30-min backoff prevents deadlock when agent crashes)
   └─ followup-digest.py ─────┴─► review agent (tools: terminal, web)
                                     │  1 send (intent) + 1 apply
                                     ▼
                       deliver_botchat.py (Hermes venv python)
                                     │  presentation="notice"
                                     ▼
                        canonical Bot Chat FIFO ──► assistant replies in own voice
                                     │  settled / queued / silent / failed
                                     └──► reconcile_pending on next digest
```

- **30-minute backoff bucket**: within the same 30-minute bucket, unchanged work produces the exact same monitor string, so crashes or lazy `[SILENT]` runs do not spin; crossing into the next bucket changes the string and wakes the reviewer again within 30–45 minutes.
- **Sender toolset narrowing**: `prompts/review.md` and `digest.usage` instruct the reviewer to call only the `terminal` tool (plus web tools for walks). `scripts/tune_cron.py` narrows the cron job's `enabled_toolsets` to `["terminal", "web"]`.

## Requirements

- Hermes Agent (compatible with `plugin.yaml` `requires_hermes`) with canonical `Bot Chat` and cron `monitor_script` support.
- `bots/live_delivery.py` in the Hermes Agent source tree for default main-session delivery. If unavailable, set `deliver_via="push"` to fall back to `hermes send`.
- Python 3.11+ (standard library only). On Windows, Git Bash / MSYS bash is recommended for the reviewer CLI examples.

## Installation

See `docs/INSTALL.md` for full steps and rollback. Quick summary:

```bash
# Option A: clone directly into Hermes plugins directory
git clone https://github.com/sebrinass/hermes-autonomous.git ~/.hermes/plugins/hermes-autonomous
# Option B: use Hermes plugin manager
hermes plugins install sebrinass/hermes-autonomous --enable
```

1. Enable the plugin in Hermes (it registers the `followups` command and `stay_silent` tool).
2. Copy `cron/followup-digest.py` and `cron/followup-wake.py` into `~/.hermes/scripts/`.
3. Create (or reuse) one cron job with these fields:
   - `name`: e.g. `proactive follow-ups`
   - `schedule`: every 15 minutes (e.g. `*/15 * * * *`)
   - `script`: `followup-digest.py`
   - `monitor_script`: `followup-wake.py`
   - `deliver`: `local`
   - model: a reliable tool-calling model; toolsets will be narrowed to `terminal` and `web` in the next step.
4. Initialize settings and narrow cron toolsets (no hardcoded job id is assumed):

```bash
python3 ~/.hermes/plugins/hermes-autonomous/scripts/followups.py setup
# Preview first, then apply. Auto-discovers the job by script/monitor/name:
~/.hermes/hermes-agent/venv/bin/python3 ~/.hermes/plugins/hermes-autonomous/scripts/tune_cron.py --dry-run
~/.hermes/hermes-agent/venv/bin/python3 ~/.hermes/plugins/hermes-autonomous/scripts/tune_cron.py
```

If auto-discovery finds zero or multiple matches, pass `--job-id <id>` explicitly.

## Configuration

Settings live in `$HERMES_HOME/plugin-data/hermes-autonomous/settings.json` (defaults from `scripts/board.py`):

- `assistant_name` (`"助手"`): display/role name of the main-session assistant, substituted into `{{ASSISTANT_NAME}}` in review rules.
- `owner_name` (`"主人"`): how the owner is referred to; substituted into `{{OWNER_NAME}}` in review rules and into the `Bot Chat` delivery notice.
- `deliver_via` (`"bot_chat"`): `"bot_chat"` (main-session FIFO) or `"push"` (fallback `hermes send`). Note: `dm_target="push"` alone does not switch to push delivery.
- `delivery_timeout_s` (`20`): max seconds (0–25) to await `Bot Chat` delivery settling.
- `dm_target` (`"push"`): target passed to `hermes send --to` only when `deliver_via="push"`.
- `timezone` (`"Asia/Shanghai"`): IANA timezone for quiet hours, daily caps, and timestamps.
- `owner_ids` (`[]`): explicit owner user ids allowed to use `/followups`; legacy `owner_id` and `AUTONOMY_OWNER_IDS` are also honored.
- `strict_owner_ids` (`False`): when `True`, only explicit `owner_ids` are treated as owner DMs.
- `multi_channel` (`True`): enable multi-channel DM intake.
- `reminder_echo` (`True`): watch system cron reminder fires for echo follow-ups.
- `mood` (`False`): optional mood/tone and walk-interest switch. Enable with `setup --mood`.
- `outing` (`False`): optional spontaneous walk windows. Enable with `setup --outing`. Both `mood` and `outing` can be enabled together via `setup --mood --outing`.
- `include_groups` (`False`): include group chats (off by default; only DM sessions by default).
- `quiet_hours` (`"23:00-08:00"`): night window with zero proactive sends/wakes.
- `cooldown_minutes` (`25`): minimum minutes between successful sends.
- `capture_interval_minutes` (`45`): minimum interval before new chat messages alone trigger capture wake.
- `share_daily_max` (`2`): maximum `share` items delivered per day.
- `outing_max_per_day` (`3`): upper bound for planned walk windows per day (actual count is 0..max_per).
- `outing_min_gap_hours` (`4`): minimum hours between consumed walk windows.
- `cron_lookback_hours` (`24`): lookback window for cron sessions; unhandled fires still expire after 6 hours.
- `outing_salt` (`""`): salt for deterministic walk plans; `setup` generates a random hex salt when empty.

Set names either by editing `settings.json` or with `setup --assistant-name <name> --owner-name <name>`. `followup-digest.py` reads `settings.json` read-only and substitutes both placeholders before printing review rules; missing or malformed settings silently fall back to `助手` / `主人`.

## Usage

- Slash command (owner only): `/followups` or `/followups list [--all] | log | doctor | close <id...> | pause [2h] | resume`.
- Model tool: `stay_silent` (`{"for": "30m"}` by default, optional `until` and `reason`).
- CLI (`scripts/followups.py`):
  - `setup` — write `settings.json` and generate `outing_salt` (`--mood`, `--outing`, `--deliver-via`, `--assistant-name`, `--owner-name`, etc.).
  - `list` / `log` — inspect active/all board items and recent sends/closes/errors.
  - `doctor` — check `state.db` tables, `deliver_via`, and `bot_chat_bridge_available` (emits a soft `hint` to use `push` if the bridge is missing, without failing `ok`).
  - `silence` (`--for 2h` / `--until ...` / `--owner-resume`) — temporary silence.
  - `close <ids...>` / `cleanup` (`--older-than 3d`) — close items or clean old `curiosity` items.
  - `digest` / `apply` / `send` — used by the cron review loop.

## Safety & privacy

- `state.db` is opened strictly read-only (`mode=ro` + `PRAGMA query_only=ON`); `wake.py` is 100% read-only on `followups.db` bytes.
- Follow-up board data is stored in a local SQLite database (`followups.db`) under your Hermes data directory; nothing is uploaded by the plugin itself.
- Quiet hours and silence windows produce zero proactive deliveries; `share` is capped daily and `echo` is capped at one plugin follow-up for cron reminders.
- `apply` isolates malformed items into `skipped` instead of aborting the batch, and closes never mute whole categories long-term (no `muted_whys`, no diary subsystem, no `update_url`).

## Uninstall / rollback

1. Restore the cron job's original `enabled_toolsets` (or disable/delete the job and remove `~/.hermes/scripts/followup-digest.py` and `followup-wake.py`).
2. Temporarily switching back to direct push without uninstalling is one setting: `"deliver_via": "push"` (with a valid `dm_target`).
3. Remove the plugin via `hermes plugins uninstall hermes-autonomous` or delete `~/.hermes/plugins/hermes-autonomous`. Plugin data in `~/.hermes/plugin-data/hermes-autonomous/` is left untouched unless you explicitly delete it.

## Tests

All tests use Python's standard library and isolated temporary `HERMES_HOME` / `HERMES_AGENT_SRC` with a fake `bots.live_delivery` and fake CLI—no real Hermes instance or remote server is touched:

```bash
python -m unittest discover -s tests
```

An optional external replay fixture directory can be supplied via `HA_FIXTURE_DIR`; when unset, fixture replay tests skip cleanly.
