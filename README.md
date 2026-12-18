# hermes-autonomous

**Your agent should remember to check on you.**

Most assistants wait. You ask, it answers, the thread closes — and the thing you mentioned on Tuesday
(you were sick, you had a meeting, you bought something) never comes back.

`hermes-autonomous` is a proactivity layer for [Hermes Agent](https://hermes-agent.nousresearch.com):
it quietly reads your past conversations, notices what is worth returning to, and comes back at the
right moment — sometimes with a useful check (weather, price, a deadline), sometimes with nothing more
than *"did your throat get better?"*

It is not a digest. It is not a task list. It does not require you to configure what it should watch.

[中文说明](README.zh-CN.md)

> This is the [`sebrinass` fork](https://github.com/sebrinass/hermes-autonomous) of
> [`xiaok/hermes-autonomous`](https://github.com/xiaok/hermes-autonomous), maintained for our own use.
> The plugin keeps its original name and MIT license.

---

## Install

You don't install anything. Just tell your agent:

> Install the plugin `sebrinass/hermes-autonomous`, enable it, configure it for this chat, and create the
> review cron job.

It installs the plugin, writes your local settings, copies the cron helpers and schedules the loop.
Nothing identifying lives in this repo — your ids end up in
`~/.hermes/plugin-data/hermes-autonomous/settings.json` (mode 0600), on your machine only.

<details>
<summary>Manual install — five commands (if your agent can't do it)</summary>

```bash
hermes plugins install sebrinass/hermes-autonomous --enable
PLUGIN=~/.hermes/plugins/hermes-autonomous
python3 $PLUGIN/scripts/followups.py setup --owner-id <id[,id2,...]> --dm-target telegram:<id>
cp $PLUGIN/cron/*.py ~/.hermes/scripts/
hermes cron create "*/15 * * * *" "Read $PLUGIN/prompts/review.md and follow it" \
  --name "proactive follow-ups" --monitor-script followup-wake.py \
  --script followup-digest.py --deliver local --failure-deliver origin
```

- **`--monitor-script` is required.** It is the wake gate; leave it out and the agent runs
  unconditionally every 15 minutes.
- **`--deliver local`** keeps normal runs from posting anything to your chat — you only hear from the
  job if it fails (`--failure-deliver origin`). The follow-ups themselves already reach you as DMs
  via `hermes send`.
- Optional debug switch: `followups.py setup --dev-log` makes each run reply with a short developer
  log (off by default; `--no-dev-log` turns it back off).

Don't know your Telegram id? Message [@userinfobot](https://t.me/userinfobot), or ask Hermes — it can
read the id of the conversation it is in.

</details>

<details>
<summary>From source (development)</summary>

```bash
git clone https://github.com/xiaok/hermes-autonomous.git ~/opt/hermes-autonomous
ln -s ~/opt/hermes-autonomous ~/.hermes/plugins/hermes-autonomous
hermes plugins enable hermes-autonomous
python3 ~/opt/hermes-autonomous/scripts/followups.py setup --owner-id … --dm-target …
```

</details>

### Upgrade

```bash
hermes plugins update hermes-autonomous
PLUGIN=~/.hermes/plugins/hermes-autonomous
python3 $PLUGIN/scripts/followups.py doctor --fix
```

Jobs created by older versions may lack `--monitor-script` (the agent then runs every 15 minutes no
matter what) or use `--deliver origin` (every run posts its final reply to your chat). `doctor --fix`
corrects the job in place with `hermes cron edit` — it never deletes or recreates it. If there is no
job at all, it prints the commands to create one. Without `--fix` it only reports.

---

## What it actually does

```
every 15 min   a cheap script asks "is anything worth waking up for?"      ~0 tokens
when yes       read the last hours of conversation, update the board
               check the weather / price / page / calendar
               decide: stay silent · act and report · ask first
               at most one message, at most three items
```

Four things have to be true before it speaks:

| Gate | Rule |
|---|---|
| Due | that specific thing is worth revisiting *now* — not a fixed 9am digest |
| New | something changed since you last talked about it; a repeat is not a follow-up |
| Sourced | it can quote what you actually said; no source, no message |
| Rationed | ≤3 items and ≤6 lines per message, 90-minute cooldown, silence 23:00–08:00 |

The first three are judgment calls the agent makes against the rubric. The last one is enforced in
code: every DM goes out through `followups.py send`, which refuses at night, during the cooldown,
for more than 3 items or more than 6 lines. A refused message is not sent and not shortened — that
run simply ends without one. The cooldown also means one message per wake at most.

And the reason it does not become noise: **your reactions are written back.** At the start of each
review the agent records how you reacted to what it sent in the last 48 hours (`accepted`,
`ignored`, `annoyed`, `useless`). Within 30 days, one `annoyed` or three `ignored` on sent items mute
that whole category (`care` / `utility` / `risk` / `curiosity`): its due items no longer wake a
review, the digest marks them held, and `send` refuses them. Muting only happens once those outcomes
have been recorded; `followups.py why` shows what is muted.

## Two kinds of value (the part most assistants miss)

- **Utility** — the meeting is tomorrow: here is the weather and when to leave.
- **Care** — you said your throat hurt. Two days later: *"better?"* No action value at all, and still
  the most important message it can send.

That is why the decision runs on two separate scoring lines. Judging only by "is this actionable"
silently deletes every caring message.

## Why this shape

We read the post-mortems so you don't have to. ChatGPT Pulse was retired nine months after launch:
its own limitation note admitted it kept suggesting work you had already finished, and v1 shipped with
no off switch. The pattern behind every dead proactive assistant is the same — fixed schedules, no
completion write-back, configuration pushed onto the user.

This one binds to events, writes every outcome back, and asks for nothing but a yes/no answer in chat.
The full teardown and the research numbers (the best models score ~66% F1 on "should I speak", with
35–48% precision) are in [`docs/RESEARCH.md`](docs/RESEARCH.md) (Chinese) and
[`docs/teardown.md`](docs/teardown.md) (Chinese).

## How it decides

- [`prompts/decide.md`](prompts/decide.md) — the rubric: what counts as worth returning to, the two
  scoring lines, the three action tiers.
- [`scripts/decide.py`](scripts/decide.py) — run any scenario offline and see the exact judgment:
  `python3 scripts/decide.py --scenario scenarios/01-throat.json`
- [`docs/DECIDER.md`](docs/DECIDER.md) (Chinese) — inputs, gates, output schema.

The conversations in `scenarios/` are made-up examples; they do not belong to any real user.

## Your data

- Only sessions that belong to **your** user id(s) are read. One person can be several ids — one per
  channel (the app, WeChat, QQ, ...): give them comma-separated, e.g.
  `followups.py setup --owner-id id1,id2`. By default only your DM with Hermes is read:
  your messages there and Hermes' replies. Group chats, threads, forum topics and channels
  (Discord/Slack threads, Telegram forum-group topics — i.e. any session Hermes records as
  `chat_type='group'`, `'thread'`, `'forum'` or `'channel'`; a Telegram private-chat topic stays
  `'dm'`) are off unless you run
  `followups.py setup --include-groups` — and once on, *everything* in those sessions is read,
  including what other members wrote there.
- State lives in `~/.hermes/plugin-data/hermes-autonomous/` (SQLite + settings, mode 0600), never in
  the repo.
- The repo ships with **no** ids, names, chats or personal scenarios — you configure them locally.

## Diary

On every cron wake, after the review work is done, the agent reads `prompts/diary.md` (inserted as
§5.5 of the review prompt) and follows it. It writes an entry only when something real happened or
something clicked — most runs write none. Writing is voluntary and never changes whether or how a DM
goes out; it is never mentioned in a DM or in the final reply.

- **Where it lives**: by default `~/.hermes/bubu-diary/diary/YYYY-MM-DD.md` (one append-only
  markdown file per day, at most 6 entries per day). Override the location with `BUBU_DIARY_HOME` /
  `BUBU_DIARY_DIR` (and the other `BUBU_DIARY_*` variables); run
  `python3 "$PLUGIN/scripts/diary.py" config` to see every setting and its source. The data stays
  outside the plugin directory, so plugin updates never touch it.
- **Commands**: `/diary` (today), `/diary 3` (last 3 days, clamped to 1–30),
  `/diary search <query>`. Owner-only, like `/followups`.
- **Tools**: `diary_read` / `diary_write` / `diary_search` in the `bubu_diary` toolset. On cron they
  are off by default; enable with `hermes tools enable bubu_diary --platform cron` (optional — the
  prompt also shows how to run `"$PLUGIN/scripts/diary.py"` directly from the terminal).
- **Inspect**: `python3 "$PLUGIN/scripts/diary.py" doctor` / `read`.
- **Not memory**: the diary is the agent's own notebook; it is never fed back into hindsight and
  never treated as confirmed facts about the owner.

## Silence

Not sending is already the default; silence is the version of that which lasts. While it is in
force, **no** DM may go out — every send path asks the same gate — while capturing, updating the
board, moving the watermark and writing the diary all keep working.

- **Model**: the review agent calls it when a message would land badly (just wrote something and
  got a flat reply, the owner is busy, the mood is off, or it simply is not sure).
  `python3 "$PLUGIN/scripts/followups.py" silence --reason "…" --for 2h`, or the `stay_silent`
  tool. Default 30 minutes, no upper limit. A call with no arguments *extends* the silence rather
  than cancelling it, on purpose.
- **Owner**: `/followups pause 2h` and `/followups resume` in chat. The owner's silence beats the
  model's, and the model can never lift it — only `resume` does.
- **Order of the gates**: night wins over silence, silence over the 90-minute cooldown, which wins
  over a muted category. `doctor` reports what is in force and until when.
- **Audit**: every change is appended to the board's log, so `/followups log` answers "why was it
  quiet then?". Turn the tool off with `followups.py setup --no-silence-tool` — the CLI and the
  `/followups pause` command stay available, and a silence that is already in force still applies.

## Shadow (test the install without pinging you)

Shadow mode runs the whole path — capture, review, every gate — but never delivers: what would have
gone out is appended to an outbox instead. The way to watch, in a real week, what the install *would*
say, with zero pings landing on you.

- **Switch**: `followups.py setup --shadow` turns it on, `--no-shadow` turns it off. The environment
  variable `AUTONOMY_SHADOW=1` / `=0` overrides the stored setting either way (how a test container
  flips an install on without editing its settings). `followups.py shadow` prints `{"on": …}`.
- **What it does**: `send` still refuses at night, during the cooldown, for muted categories, for more
  than 3 ids or more than 6 lines — exactly as it would for real. A message that passes goes to
  `<HERMES_HOME>/plugin-data/hermes-autonomous/outbox/YYYY-MM-DD.jsonl`, one JSON line per would-be
  DM, with the ids, the body, the target and `"reason": "shadow"`. Nothing else changes: the item is
  not booked (`sends` stays 0), but the 90-minute cooldown still runs.
- **Reading it**: `followups.py log --timeline` (also `/followups log --timeline`) merges the outbox
  with the board's decisions, newest first, `--days N` widens the window (default 7):

  ```
  2026-12-17 14:05 [shadow] ids 12,15 · ☔ Tokyo tomorrow: 80% chance of rain
  2026-12-17 13:40 [decided] #7 silent — no news on checkup results
  ```

- **Two caveats**: shadow mode writes no `sends`, so turning it off later leaves those items free to go
  out for real; and `doctor` reports `settings.shadow` as a **WARN** while it is on (it is a state you
  chose, so `ok` stays true, and `doctor --fix` will not switch it off — only `setup --no-shadow` does).

## Reminders (say it once, or ask once)

The plugin can also do the thing you asked for: *"go ahead and ask whether it is done — at most once"*.
A follow-up carries a `contract`, the promise about how many times it may be spoken. The promise is
kept by code (`DUE_SQL`, the due predicate), not by a prompt, because a prompt has no force over the
model.

| `contract` | promise | use it for |
|---|---|---|
| `open` (default, empty) | none: the revisit decides, exactly as before | anything that ends on its own, or that you are unsure about |
| `notice` | told once, never spoken of again | a code, a price, "it will rain tomorrow", when tickets go on sale |
| `reminder` | said once, then asked once | exercise, a form to hand in, a clinic visit, something they promised |

`kind` (`health`, `paperwork`, `trip`, anything you like) is only a label — nothing is judged by it.
`contract` is the promise, and the two stay apart, so a new label never needs a new rule.

Register it wherever the thing is known — the reminder job, or your own shell:

```bash
python3 $PLUGIN/scripts/followups.py remind --key exercise-0618 --subject "morning run" \
  --at +2h --contract reminder
```

`--key` is a stable identifier (put a date in it); reusing it **updates** the same item instead of
adding another. `--contract notice` gives the "just tell me" shape.

**How a cron job hooks up** — both shapes end in the same `remind` call:

1. **A normal job** (an agent runs): the last line of the job's prompt calls `remind`, so the agent
   tells you and the board records the promise.
2. **A `no_agent` job** (a script only, no tokens spent): the script prints the reminder line itself and
   then calls `remind`.

Two things to know about the cap. It lives in `DUE_SQL`, not in a prompt: a capped item simply
stops being due — it is not merely held back, and `send` refuses it as `not_due`. And it counts the
sends the board has recorded: a message `followups.py send` delivered, or one the job itself delivered
when it registered with `--told`. Pass `--told` from a job that prints or sends the reminder itself
(the cron reply, the script's line), and the promise counts that message — a `notice` is then never due
again. Without it, the board assumes nothing has been said yet, which is the right reading for a job
that only records the intent.

    python3 $PLUGIN/scripts/followups.py remind --key exercise-0618 --subject "morning run" \
      --at +2h --contract reminder --told --text "time for your run"

The review prompt still says "nothing new compared to the last message, no resend", which is the
second line of defence for the case where the job delivered through some other route.

## Test it on a container first

> Want to run the whole thing on a separate test instance before touching the real one?
> See [`TESTBED.md`](TESTBED.md) — container requirements, install, setup, cron, the
> mechanism-only tests that spend no model calls, a smoke checklist and a five-day record
> template.

## What it touches (disclosure)

- **Reads** the Hermes session database `~/.hermes/state.db` — read-only, only sessions owned by your
  user id(s): user and assistant turns in your DM; group, thread, forum and channel sessions (all
  members' messages) only with `include_groups`.
- **Reads** Hermes' cron job store `~/.hermes/cron/jobs.json` (read-only) when `doctor` runs — also
  once at the end of `setup` — to find this plugin's job. If the store can't be read it falls back to
  `hermes cron list`. Besides that it reads only its own settings.
- **Writes** its own data directory `~/.hermes/plugin-data/hermes-autonomous/`
  (SQLite board + `settings.json`, mode 0600; plus a `send.lock` file).
- **Copies** the two cron helpers (`cron/followup-wake.py`, `cron/followup-digest.py`) into
  `~/.hermes/scripts/` at install time — your agent does this, or you do with the `cp` above. That is
  where the job's `--script` / `--monitor-script` names are looked up.
- **Modifies its own cron job** with `doctor --fix`: `hermes cron edit <id> --monitor-script … --deliver
  local --failure-deliver origin` on the job it recognises as this plugin's. Never another job, never
  delete or recreate; without `--fix` it only reports.
- **Network**: the plugin code makes no requests. During a review your agent may look things up
  (weather, prices, news) using Hermes' own tools — that traffic belongs to Hermes, not to this plugin.
- **Shell**: `/followups` runs one local Python helper (`scripts/followups.py`) with
  `sys.executable`; the cron helpers are plain Python. `followups.py` starts `hermes` in two places:
  `doctor` (`hermes cron list` as the fallback above, `hermes cron edit` with `--fix`) and
  `followups.py send`, which runs `hermes send` to deliver the DM after its gates pass. During a review
  the agent itself uses its terminal tool to run this plugin's helpers (`followups.py digest`,
  `followups.py send`, `followups.py apply`, …). The offline tool `scripts/decide.py` calls `hermes -z`
  for one tool-less model call — only when you run it yourself. No hook, no background thread, no
  approval bypass.
- **Credentials**: none. Your Telegram ids live in the plugin's own `settings.json` (0600) — not in
  `.env`, `auth.json` or any keychain.
- No telemetry, no analytics.

## Docs

[中文说明](README.zh-CN.md) · [Design](docs/DESIGN.md) (Chinese) ·
[Research](docs/RESEARCH.md) (Chinese) · [Decider](docs/DECIDER.md) (Chinese) ·
[Teardown](docs/teardown.md) (Chinese)

Tested with Hermes Agent 0.22.2 (`requires_hermes: ">=0.22.2"`).

MIT.
