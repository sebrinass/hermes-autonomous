# Changelog

All notable changes to this project are documented in this file. This project follows semantic versioning and is licensed under the MIT License.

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
