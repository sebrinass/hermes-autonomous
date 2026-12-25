# Installation, Configuration, and Rollback

This guide covers deploying `hermes-autonomous` on a standard Hermes Agent installation. All commands use standard local tooling; review every path before applying changes on a live Hermes profile.

## 1. Prerequisites

- Hermes Agent with canonical `Bot Chat` session support, cron jobs supporting `script` + `monitor_script` hash-gated wakeups, and `cron.jobs` (`update_job`, and `load_jobs` or `get_jobs` for auto-discovery).
- Python 3.11+.
- For default main-session delivery: `bots/live_delivery.py` under your Hermes Agent source tree (by default `~/.hermes/hermes-agent`), plus a Hermes venv Python (`~/.hermes/hermes-agent/venv/bin/python3`) able to import it.
  - If that bridge is not available on your platform, set `deliver_via="push"` and configure `dm_target` to use `hermes send` instead.
- Optional POSIX environment: on Windows, Git Bash / MSYS provides bash for running CLI templates.

## 2. Install plugin files

1. Place the repository at `$HERMES_HOME/plugins/hermes-autonomous` (when `HERMES_HOME` is unset, it defaults to `~/.hermes`):

   ```bash
   git clone <repo-url> ~/.hermes/plugins/hermes-autonomous
   ```

   You may also install it with `hermes plugins install <repo-url>` and enable it in Hermes configuration. Enabling loads `plugin.yaml` (`name: hermes-autonomous`, `version: "1.1.0"`), registers `/followups`, and exposes `stay_silent`.

2. Copy the two cron wrapper scripts into Hermes' script directory:

   ```bash
   mkdir -p ~/.hermes/scripts
   cp ~/.hermes/plugins/hermes-autonomous/cron/followup-digest.py ~/.hermes/scripts/
   cp ~/.hermes/plugins/hermes-autonomous/cron/followup-wake.py ~/.hermes/scripts/
   ```

3. Initialize settings and local SQLite state, then run a diagnostic:

   ```bash
   PY=~/.hermes/hermes-agent/venv/bin/python3
   PLUGIN=~/.hermes/plugins/hermes-autonomous
   "$PY" "$PLUGIN/scripts/followups.py" setup
   "$PY" "$PLUGIN/scripts/followups.py" doctor
   ```

   `doctor` returns JSON. `ok` reflects `state.db` table availability and push target configuration. `checks.bot_chat_bridge_available` reports whether the plugin bridge and live-delivery module (or Hermes venv python) are present; when `deliver_via` is `bot_chat` and the bridge is missing, a soft `hint` suggests switching to `"push"` without flipping `ok` to false.

## 3. Create or reuse the cron job

Create one cron job (or reuse an existing follow-up job) with:

- `name`: `"proactive follow-ups"` (any clear name works if auto-discovery also matches script/monitor fields)
- `schedule`: every 15 minutes, e.g. `"*/15 * * * *"`
- `script`: `"followup-digest.py"`
- `monitor_script`: `"followup-wake.py"`
- `deliver`: `"local"`
- model / provider: your preferred tool-calling model
- `enabled_toolsets`: initially `["terminal", "web"]` (or narrow via `tune_cron.py` below)

Create it through Hermes' normal cron management interface (CLI or dashboard) so official storage and locking are used.

## 4. Narrow cron toolsets with `tune_cron.py`

The reviewer prompt is designed for a minimal tool surface: `terminal` for `followups.py send` / `apply`, and `web` for read-only walks. Too many extra tools can cause wrong-tool calls and wasted tokens. The plugin never edits cron jobs on its own—run `tune_cron.py` once after deployment:

```bash
cd ~/.hermes/plugins/hermes-autonomous
~/.hermes/hermes-agent/venv/bin/python3 scripts/tune_cron.py --dry-run
~/.hermes/hermes-agent/venv/bin/python3 scripts/tune_cron.py
```

### How target selection works

- **Explicit `--job-id <id>`**: uses that exact job id. With `--dry-run` it only prints the planned patch. Without `--dry-run`, if `get_job` is available it verifies the job exists, then calls `cron.jobs.update_job(job_id, {"enabled_toolsets": ["terminal", "web"]})`.
- **Auto-discovery (no `--job-id`)**: loads jobs via `cron.jobs.load_jobs()` (falling back to `get_jobs()` when `load_jobs` is absent) and matches a job dict when any of these hold:
  - `script == "followup-digest.py"`
  - `monitor_script == "followup-wake.py"`
  - `name.lower() == "proactive follow-ups"`
- **Exactly 1 match**: that job's `id` is selected. `--dry-run` prints `{"ok": true, "dry_run": true, "job_id": ...}` and never calls `update_job`.
- **0 or multiple matches**: prints `{"ok": false, "error": ...}` and exits with a non-zero status, for both normal and `--dry-run` runs. Nothing is modified—re-run with `--job-id <id>` to choose explicitly.

`HERMES_AGENT_SRC` overrides where `cron.jobs` is imported from (default `~/.hermes/hermes-agent`), and `HERMES_HOME` is set before import. The script uses official `cron.jobs.update_job` rather than editing `jobs.json` by hand.

## 5. Configure behavior

Edit `$HERMES_HOME/plugin-data/hermes-autonomous/settings.json`, or use `scripts/followups.py setup` flags:

- Names: `assistant_name` (default `"助手"`) and `owner_name` (default `"主人"`). They replace `{{ASSISTANT_NAME}}` and `{{OWNER_NAME}}` in `prompts/review.md` when `followup-digest.py` builds the cron prompt, and `owner_name` also appears in the `Bot Chat` delivery notice. No personal nickname is hardcoded.
- Delivery: `deliver_via` is `"bot_chat"` by default. For legacy `hermes send` delivery use `setup --deliver-via push --dm-target push` (or another channel target). `dm_target: "push"` by itself does not switch away from `bot_chat`.
- Optional switches: `mood` and `outing` default to `false`. Enable them with `setup --mood --outing` (or disable with `--no-mood --no-outing`).
- Windows, caps, and owner ids: `quiet_hours` (`"23:00-08:00"`), `cooldown_minutes` (`25`), `capture_interval_minutes` (`45`), `share_daily_max` (`2`), `owner_ids` (`[]`), `strict_owner_ids` (`false`), `timezone`.

## 6. Verify operation

- `/followups doctor` and `/followups list` from an owner session.
- `python3 ~/.hermes/plugins/hermes-autonomous/scripts/followups.py digest` should emit one JSON object.
- `followup-wake.py` should print either `quiet` or `work <16-hex-fp> b<bucket>` and never modify `followups.db` bytes.
- On a real reminder fire, confirm `send` delivers into canonical `Bot Chat` and `apply` advances watermarks and marks fires seen.

## 7. Rollback

1. **Restore cron toolsets**: using the backed-up value from before tuning, call `cron.jobs.update_job(job_id, {"enabled_toolsets": previous_value})` (pass `None` if the job previously inherited all tools), or set it back via Hermes' cron UI/CLI. If uninstalling entirely, disable/delete the cron job and remove `~/.hermes/scripts/followup-digest.py` and `followup-wake.py`.
2. **Switch delivery or code back**:
   - To revert only delivery to direct push while keeping this code: set `"deliver_via": "push"` and a valid `dm_target` in `settings.json`.
   - To revert code fully: restore your backed-up plugin directory to `~/.hermes/plugins/hermes-autonomous/`, restore backed-up `followup-digest.py` and `followup-wake.py` into `~/.hermes/scripts/`, and restore `settings.json` from `$HERMES_HOME/plugin-data/hermes-autonomous/`.
3. **Database compatibility**: migrations only add columns/defaults and do not drop legacy columns. If rolling back to much older code and seeing schema issues, restore the pre-upgrade `followups.db` snapshot (including WAL/SHM files if present).
4. Re-run `followups.py doctor` and `list` to confirm normal operation.

## 8. Running tests offline

From the repository root:

```bash
python -m unittest discover -s tests
```

Tests run entirely in temporary directories with fake `bots.live_delivery` modules and fake CLI binaries. They never touch your real `~/.hermes` or invoke the real `hermes` binary. Setting `HA_FIXTURE_DIR` additionally enables read-only fixture replay tests; without it those tests skip.
