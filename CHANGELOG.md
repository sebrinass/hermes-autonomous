# Changelog

All notable changes to this project are documented in this file. This project follows semantic versioning and is licensed under the MIT License.

## [1.3.0]

- **Typed notes with TTL**: fixed a one-off "not today" remark being generalized into a permanent rule. `notes` now carry a `kind` column (`fact` default, `pref`); legacy rows migrate in place to `fact`. `add_note(conn, text, now, kind="fact")` normalizes unknown kinds to `fact` and refreshes the timestamp of an existing same-kind/same-text row instead of duplicating it. `recent_notes(conn, limit=12, settings=None, now=None)` filters by TTL (`notes_fact_days` 14 days for `fact`, `notes_pref_days` 30 days for `pref`; malformed values fall back to defaults), then returns the most recent entries in chronological order: `MM-DD HH:MM text` for facts and `[长期偏好·MM-DD 记] text` for preferences. New helpers `list_notes` and `delete_note`.
- **Apply / digest**: `apply.notes` accepts plain strings (`fact`) or `{"text", "kind"}` objects (invalid items go to `skipped`, unknown kinds normalize to `fact`); `digest` adds a `notes_legend` line and a typed `usage.apply_template.notes` example.
- **CLI & prompt**: new `followups.py notes [list]`, `notes del <id>` and `notes clear-facts`; `prompts/review.md` spells out three tiers (one-off → no notes, `fact` 14 days, `pref` 30 days only with explicit long-term wording) and keeps reminder-echo follow-ups for fitness/training cron fires unless an explicit `kind=pref` preference exists or the owner already replied / agreed on a new time that turn.

## [1.2.0]

- **Daily chat cadence budget**: non-business proactive sends/pings are capped at `daily_chat_max` (2, clamped 0–2) with a `chat_min_gap_minutes` (90) minimum gap. `utility` items and cron reminder echoes (`origin=cron`) are exempt; `care`/`curiosity`/`share`/pings are charged. `send` refuses over-budget sends with `daily_budget` / `chat_gap`; `digest` exposes `chat_budget` and defers due charged items instead of dropping them. `wake.py` emits a read-only `defer` material when the gate blocks due charged items (so deferral and jitter run the same day instead of firing at next-day 08:00 sharp) and an `expire` material for overdue active rows; `share_weekly_caps`, `daily_chat_max` and other numeric settings tolerate malformed values; immediate `now` targets are not jittered; ambiguous deliveries confirmed later are charged exactly once and failed queued sends clear their placeholder receipt fields.
- **Pure-chat pings**: `send --ping --text "..."` sends a no-item chat ping through `Bot Chat`; digest offers deterministic 0–2 daily ping windows (`digest.ping`, `chat_ping_idle_hours` = 6h idle) and `usage.ping_example`; queued/ambiguous/silent/failure paths reconcile through `pending_receipts` without creating follow-up rows.
- **Interest roulette & outing pool**: `interests` setting plus `/followups interests list|add|remove|reset`; digest walk windows include deterministic `focus` from the interest pool, recent shares and weekly caps. `share` expires in 2 days, `share_weekly_caps` defaults to repo 1 / video 2 per 7 days, and `outing_pool_max` (6) evicts the oldest active `origin=outing` items with `outcome=evicted`.
- **Natural chat tone**: `compose_notice` and `compose_ping` now ask the main session to speak in its own casual voice (1–2 sentences, do not dump all details up front, expand only when asked) with optional short tone hints.
- **Slow mood v1.2**: mood is auto-computed from real interaction (complaints, send errors, replies within 4h), uses `good`/`normal`/`low` with a 12-hour minimum dwell and a 24-hour signal window, exposes `tone_hint`, and ignores any model-supplied `mood` field in `apply`.
- **Config & CLI**: new settings `daily_chat_max`, `chat_min_gap_minutes`, `chat_jitter_minutes`, `chat_ping`, `chat_ping_idle_hours`, `interests`, `outing_pool_max`, `share_weekly_caps`; new `setup` flags (`--interests`, `--daily-chat-max`, `--chat-ping/--no-chat-ping`, `--outing-pool-max`, `--chat-min-gap-minutes`, `--chat-jitter-minutes`, `--chat-ping-idle-hours`) and `interests` CLI/command. Schema migration adds `origin` and `share_kind` columns and backfills historical cron rows.

## [1.1.1]

- Emit a 32-character lowercase hex `delivery_id` as required by `bots.live_delivery`, and enforce the same format in the test bridge.
- Re-exec `tune_cron.py` with Hermes' own venv Python when the calling interpreter lacks cron dependencies.
- Exclude intent notices and `[Cronjob ...]` outputs from owner-message intake so they never look like owner replies.
- Allow patch-level `plugin.yaml` version bumps in the prompt redline test.

## [1.1.0]

- **Main-session consolidation**: default delivery is now canonical `Bot Chat` (`deliver_via: "bot_chat"`) through `bots.live_delivery` with `presentation="notice"`, storing the assistant's real settled reply. Direct `hermes send` remains available via explicit `deliver_via: "push"`.
- **Receipt reconciliation**: queued or ambiguous deliveries are tracked in `pending_receipts` and reconciled in batch during subsequent `digest` runs, reverting failed sends exactly once and handling `[SILENT]` without burning send counts.
- **Deadlock-free 30-minute backoff monitor**: `wake.py` stays 100% read-only and emits `quiet` or `work <fp16> b<30-min bucket>` so crashed or lazy review rounds self-heal on bucket rollover without busy-looping inside a bucket.
- **Echo & deduplication hardening**: cron reminder echo follow-ups are capped at one plugin check-in; items already delivered via `botchat:` receipts reject `already_covered` self-closure while owner replies close normally.
- **Cron toolset narrowing**: `prompts/review.md` and `digest.usage` pin command execution to the `terminal` tool. `scripts/tune_cron.py` narrows `enabled_toolsets` to `["terminal", "web"]` with `--dry-run` preview and script/monitor/name auto-discovery (no hardcoded job id).
- **Configurable names & open-source hygiene**: added `assistant_name` and `owner_name` settings with generic defaults (`助手` / `主人`), prompt placeholder substitution, `doctor` bridge checks with soft fallback hints, English README/INSTALL documentation, and a repository hygiene test.

## [1.0.0]

- Refactored the plugin into a compact standard-library core (`board`, `intake`, `gates`, `sender`, `review`, `mood`, `wake`) behind a thin CLI (`followups.py`).
- Added multi-channel DM wrapper stripping and deduplication, read-only `state.db` intake, watermark cursors, and bounded context windows.
- Added `notice` vs `echo` contracts, 25-minute send cooldown, quiet hours, temporary silence, and daily share caps.
- Added optional mood (`mood`) and deterministic probabilistic walk (`outing`) switches, both off by default.
- Added fault-tolerant `apply` with per-item `skipped` isolation and auto-snooze of unhandled due items.
