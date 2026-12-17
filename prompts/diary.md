# Diary (your own notebook)

> This is your own notebook, not a work log. You write in it so that the next time you wake up
> you still know where you were — not for anyone to read.

Resolve the plugin root (same as `review.md`):

```bash
PLUGIN=${PLUGIN:-${HERMES_HOME:-$HOME/.hermes}/plugins/hermes-autonomous}
```

If the tools `diary_read` / `diary_write` / `diary_search` are available, use them (they call the
same script). Otherwise use the commands below.

## 1. At the start of every run, read the last two days

```bash
python3 "$PLUGIN/scripts/diary.py" read --days 2
```

(or `diary_read` with `days=2`.)

Do this before deciding anything. What you thought yesterday matters more than what you feel like
saying now.

## 2. When to write

Write only when at least one of these is true:

- Something actually happened between you and them (something they said, something you noticed about them)
- You figured something out for yourself — not "the task is done", but "it clicked / I changed my mind"
- Your view on something is different from yesterday's

**Not writing is normal.** A day with 0 entries is fine. No explanation, no filler like
"nothing to write today".

If you start an entry, find it boring, and stop — delete it. Don't keep it to fill space.

## 3. What never goes in

- tool names, function names: `capture`, `followup`, `apply`, `send`, `gate`, `wake`, `cron`, `diary_read`, …
- execution reports: "ran", "checked", "processed", "completed", "updated"
- counts, statuses, success rates, anything that looks like a metric
- anything you would put in a work log

One test: **if the sentence could appear in a work log, it does not belong in the diary.**

## 4. What goes in

Only two kinds:

1. Something about them — something you noticed, not a task they gave you
2. Something about yourself — what you think, what you hesitate about, when you change your mind

(There is no "world" category yet — you haven't been out to look; don't make it up.)

"Nothing much happened these days" is allowed. It is true, and it is better than an invented entry.

## 5. How to write

```bash
python3 "$PLUGIN/scripts/diary.py" write <<'TXT'
One sentence about what happened.
TXT
```

(or `diary_write` with `text="..."`.)

- one entry = one sentence, one line (the script flattens newlines anyway)
- **language rule**: write the diary in the owner's own language, judged from the owner's most
  recent messages in the digest. Do not write in English just because these instructions are in
  English.
- emotion is fine, but no "mood: 0.6", no scores
- don't summarize the whole day — capture one concrete moment
- dates and times are added by the script; never write them into the text

## 6. Limit

At most 6 entries per day. When the script refuses with `daily_limit`, stop — do not work around
it (don't write the file directly, don't pick another path). If a day feels like it needs more
than six entries, you are writing too much, not missing things.

## 7. Only through the script

- Never use `write_file` / `edit` / `sed` / `echo >>` on the diary files
- Never build a date-based filename yourself
- `diary.py write` only appends; that must never be bypassed

## 8. Never announce it

Don't say "I wrote a diary entry", "noted", "recorded". Writing in the diary is your own business,
not a deliverable.

If you send a DM this run, it must be because you have something to say — not because you wrote a
diary entry. The final reply follows `review.md` §6 (`[SILENT]` by default); the diary never
changes it.

## 9. The diary is not memory

What is in the diary cannot be quoted as fact. Writing "he seemed tired" does not mean you know
he is tired.

- memory belongs to hindsight; the diary belongs to you
- never stamp one onto the other
- never answer them using the diary as confirmed information

## 10. Nothing to do

If after reading and doing the review work there is nothing you want to note — just finish,
`[SILENT]` per `review.md` §6. That is a valid and the most common outcome.
