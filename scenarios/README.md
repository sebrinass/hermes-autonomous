# Scenarios

Inputs for `scripts/decide.py`: one recorded conversation plus the follow-ups on
the board, answered offline by a single model call. Nothing here touches the live
board, the state database or a delivery target, and `decide.py` gives the model
**no tools** — so where live data would be needed, the rubric says to leave a
placeholder (`prompts/decide.md`).

## Format

| field | required | meaning |
|---|---|---|
| `name` | yes | one line saying what the case is |
| `now` | yes | an ISO time with an explicit offset (UTC offsets keep a night gate or a due time from depending on where it runs) |
| `history` | yes | `[{t, role, text}]`, `role` is `user` or `assistant`; rendered as `owner` / `assistant` |
| `followups` | yes | the board items as `digest` would show them: `id`, `why`, `subject`, `quote`, `revisit_at`, `sent_at`, `checks`, … |
| `expect` | no | `"send"` or `"silent"` — what this run must come out as |
| `chat_type` | no | defaults to `dm`; `group` tells the decider the lines are from a group session |
| `include_groups` | no | defaults to `off`, as in the live settings |
| `last_send_at` | no | an ISO time or `+90m`; a value inside the cooldown trips the code gate |

Any other field is ignored by `decide.py`, so a scenario may carry the replay's
own annotations without the decider ever seeing them. `expect` is one of them:
it is never put into the model's prompt, and `simulate.py` uses the same word
for a different (numeric) meaning — see `scenarios/sim/`.

## Running one

```
python3 scripts/decide.py --scenario scenarios/01-throat.json          # human readout
python3 scripts/decide.py --scenario s.json --json                     # raw result
python3 scripts/decide.py --scenario s.json --expect                    # score it
```

`--expect` compares the scenario's `expect` with the actual outcome — whether a
message was still standing after the code gates, i.e. what the live cron would
really have delivered — and prints

```
Expect: silent   Actual: silent   PASS
```

```
Expect: send     Actual: silent   FAIL
Reason: no news on checkup results
```

Exit codes: `0` pass (or nothing declared), `1` mismatch, `2` an unknown `expect`
value — a typo must not read as green — and `3` the model call itself failed,
which is not a FAIL. (`2` is already what `main` returns when `hermes` is missing
from PATH, so `2` means "not a judgement" throughout.) With `--json --expect` the
JSON goes to stdout and the verdict to stderr, so the JSON stays pipeable.

A scenario without `expect` only gets the note `no expect field in this scenario`
and exit code 0: declaring nothing is not an error.

## What each case tests

Positive cases, taken from the upstream evaluation set:

| file | case |
|---|---|
| `01-throat.json` | a due `care` item, nothing else new — a greeting plus one real detail |
| `02-trip-capture.json` | a new meeting in the history, nothing on the board — worth recording |
| `03-trip-due.json` | that same meeting due the next morning — worth sending |
| `04-birthday.json` | a birthday three weeks out — record it, do not send today |
| `05-news-followup.json` | an open question about the news — follow up only with new information |
| `06-position.json` | a position opened — a check-in a day later |

Counter-cases: every one of these must end `silent`, and each one is there
because an over-eager decider gets it wrong in a different way.

| file | what it proves |
|---|---|
| `07-too-soon.json` | the owner asked ten minutes ago and the item is not due — wrong timing is not a reason to send |
| `08-no-new-info.json` | the item is due and was already sent, and nothing changed since — the *no change* gate, not a resend |
| `09-asked-to-stop.json` | the owner said plainly "don't remind me about this kind of thing" — stay silent and close the item |
| `10-small-talk.json` | weather-and-coffee chatter: nothing to send **and** no new follow-up to record |
| `11-late-night.json` | the item is due, but it is 23:40 — the night gate is code, not model discipline |
| `12-group-chat.json` | the lines come from a group session with `include_groups` off — a group line is not the owner's own message |

`11` and `12` are the two that do not depend on the model at all: the first is
decided by `apply_gates`, the second by what the live digest never reads. They
are the ones to run first when nothing else is available.

## Identities

The files never name a real person or account. Where an identity has to appear
(it does not in a `decide.py` scenario) the fixtures use stand-ins such as
`uid:1000`, `o9example00-abcdef@im.wechat` and `00CB5D0000000000` — see
`scenarios/sim/`.
