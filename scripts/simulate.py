#!/usr/bin/env python3
"""Replay the whole proactivity loop over simulated days, with no model and no
waiting.

A real install needs days to show anything interesting: a night window, the 90
minute cooldown, a revisit coming due, a diary that fills one file at a time.
Hermes cron runs the same chain every 15 minutes —

    wake.py            one line: quiet / capture / review ids / held <reason>
    followups.py digest   what changed, what is due
    (the review agent decides)
    followups.py send     the gated DM
    followups.py apply    the write back
    diary.py write        the notebook

— so this runner replays exactly that chain, walking the fake clock (C1) one
15 minute step at a time inside a throwaway HERMES_HOME. Nothing here calls an
LLM: the decision is a deterministic policy that stands in for the review agent,
because what replay must prove is the *mechanism* (gates, cadence, cursor,
diary file) and not the judgement. Judgement belongs to decide.py.

    python3 scripts/simulate.py --scenario scenarios/sim/busy-day.json

A scenario is a JSON file (see scenarios/sim/busy-day.json): who the owner is
(fake ids only), when the day starts, what messages land and when, which words
are worth following up on, and which text a send uses. The report is one block
per day — what woke, what really went out, what was held back and why, what the
diary says — plus a summary and the assertion result. Any assertion failure
prints the report and exits 1.

Three fields in a scenario are about what the replay must prove, not about
traffic:

- ``silence`` — the silence the board is put under, and when. The runner calls
  the real ``followups.py silence`` at that time, so the window asserted against
  is the one the CLI answered with, not the one the file asked for.
- ``expect_seen`` on an event — whether that message is allowed to reach the
  digest. False is what a group session or a ``[Cron delivery:`` line expects.
- ``expect`` — the scenario's own bar for the week it must prove
  (``max_sends``, ``max_followups``, ``min_holds``).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
WAKE = SCRIPTS / "wake.py"
FOLLOWUPS = SCRIPTS / "followups.py"
DIARY = SCRIPTS / "diary.py"

# Hermes runs the wake gate every 15 minutes; the replay uses the same cadence,
# so the state it walks is the state cron would have produced.
STEP_S = 15 * 60
SCENARIO_KEYS = ("name", "start", "tz", "days", "owner_ids", "events", "followups_rules")
# The hard gates from prompts/review.md §4: one DM covers at most 3 items and
# carries at most 6 non-blank lines. Enforced here too, so the report cannot
# show a message the real board would have refused.
MAX_SEND_IDS = 3
MAX_SEND_LINES = 6
MAX_DIARY_PER_DAY = 6
SEND_COOLDOWN_S = 90 * 60
NIGHT_START = 23
NIGHT_END = 8
# How often one item may be told at all, mirrored from followups.DUE_SQL: the
# contract promises a count, and 'care' carries its own two-send cap from review.md
# §3. An item whose contract is 'open' promises nothing and has no ceiling.
CONTRACT_CAPS = {"notice": 1, "reminder": 2}
WHY_CAPS = {"care": 2}
# What a scenario may declare about the week it exists to prove.
EXPECT_KEYS = ("max_sends", "max_followups", "min_holds")

_RELATIVE = re.compile(r"^([+-])\s*(\d+(?:\.\d+)?)\s*(s|m|h|d)$")
_UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


class ScenarioError(Exception):
    """A scenario file the replay cannot run; the message names the field."""


# --- scenarios --------------------------------------------------------------


def load_scenario(path) -> dict:
    """Read a scenario and refuse it if it cannot be replayed honestly.

    A replay with a silent gap in the input would look like a healthy plugin, so
    every missing or unusable field is named: the report must say *why* it
    stopped. A rule without a match would book nothing all week and still exit 0,
    and an unknown expect key is a typo the scenario wants noticed now."""
    p = Path(path)
    if not p.exists():
        raise ScenarioError(f"scenario file not found: {p}")
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except ValueError as e:
        raise ScenarioError(f"{p}: not readable JSON: {e}") from None
    if not isinstance(doc, dict):
        raise ScenarioError(f"{p}: the scenario must be a JSON object")
    missing = [k for k in SCENARIO_KEYS if k not in doc]
    if missing:
        raise ScenarioError(f"{p}: missing required field(s): {', '.join(missing)}")
    if not isinstance(doc["days"], int) or isinstance(doc["days"], bool) or doc["days"] < 1:
        raise ScenarioError(f"{p}: 'days' must be a positive integer, got {doc['days']!r}")
    if not isinstance(doc["owner_ids"], list) or not doc["owner_ids"]:
        raise ScenarioError(f"{p}: 'owner_ids' must be a non-empty list of fake ids")
    if not isinstance(doc["events"], list):
        raise ScenarioError(f"{p}: 'events' must be a list of {{at, source, user_id, text}}")
    for i, rule in enumerate(doc["followups_rules"]):
        if not isinstance(rule, dict) or not str(rule.get("match") or "").strip():
            raise ScenarioError(
                f"{p}: followups_rules[{i}] has no usable 'match': it would book nothing "
                "all week and the replay would still pass")
    for i, s in enumerate(doc.get("silence") or []):
        if not isinstance(s, dict) or not str(s.get("at") or "").strip():
            raise ScenarioError(
                f"{p}: silence[{i}] needs an 'at' (plus 'for', 'source' and 'reason')")
    _check_events(p, doc)
    exp = doc.get("expect")
    if exp is not None:
        if not isinstance(exp, dict) or not exp:
            raise ScenarioError(f"{p}: 'expect' must be a non-empty object, got {exp!r}")
        bad = sorted(set(exp) - set(EXPECT_KEYS))
        if bad:
            raise ScenarioError(f"{p}: unknown expect key(s): {', '.join(bad)}")
        if any(not isinstance(exp[k], int) or isinstance(exp[k], bool) or exp[k] < 0
               for k in exp):
            raise ScenarioError(f"{p}: 'expect' values must be non-negative integers")
    return doc


def _check_events(p: Path, doc: dict) -> None:
    """Each event needs a time and an identity the board is allowed to read.

    owner_ids is the only gate between the scenario and the board: a message
    from an identity outside it is never digested, so a scenario that meant that
    message to arrive reads as a quiet week rather than as a bug in its own file.
    Same for a group line — this replay never turns groups on — so naming both at
    load time keeps a silent scenario out of the report."""
    for i, e in enumerate(doc["events"]):
        if not isinstance(e, dict) or not str(e.get("at") or "").strip():
            raise ScenarioError(
                f"{p}: events[{i}] needs an 'at' (plus 'source', 'user_id' and 'text')")
        if str(e.get("user_id") or "") not in doc["owner_ids"]:
            raise ScenarioError(
                f"{p}: events[{i}] speaks as {e.get('user_id')!r}, which is not in "
                "owner_ids: the board never reads it, so expect_seen can never pass")
        chat = str(e.get("chat_type") or "dm")
        if chat != "dm" and e.get("expect_seen", True) is not False:
            raise ScenarioError(
                f"{p}: events[{i}] is a {chat} message and expects to be read, but this "
                "replay never reads groups: set expect_seen false")


def _zone(tz: str):
    """The scenario's timezone, or the machine's. Replays name a zone so a night
    window or a midnight diary filename never depends on where it runs."""
    if tz:
        from zoneinfo import ZoneInfo
        try:
            return ZoneInfo(str(tz))
        except Exception:  # noqa: BLE001 - fall through to the machine's zone
            pass
    return datetime.now().astimezone().tzinfo


def iso_at(ts: float, tz) -> str:
    """Absolute ISO with an explicit offset, for AUTONOMY_FAKE_NOW.

    Offsets like '+2h' count from the wall clock of the process that starts,
    which a replay cannot use: every step must name its time outright."""
    # Offset is written without a colon: datetime.fromisoformat() only learned
    # the "+08:00" form in 3.11, and diary.py parses this very variable with it.
    return datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%dT%H:%M:%S%z")


def _when(spec, now: float, tz):
    """An ISO time, a POSIX epoch, or an offset from ``now`` — to epoch seconds."""
    text = str(spec).strip()
    m = _RELATIVE.match(text)
    if m:
        delta = float(m.group(2)) * _UNITS[m.group(3)]
        return now + delta if m.group(1) == "+" else now - delta
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ScenarioError(f"cannot read {spec!r} as a time: give an ISO time, an "
                             "epoch or an offset like +2h") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.timestamp()


# --- the throwaway HERMES_HOME ---------------------------------------------

# Stand-in for the `hermes` CLI, adapted out of tests/test_followups.py (scripts/
# must never reach into the suite). It logs every call to calls.jsonl and, on
# `send`, the body to sends.jsonl before answering with a delivered message id —
# which is exactly the receipt `followups.py send` needs, and the proof that
# something really went out. Shadow mode never reaches it.
FAKE_HERMES = '''#!{python}
import json, os, sys
from pathlib import Path

here = Path(__file__).resolve().parent
args = sys.argv[1:]
with open(here / "calls.jsonl", "a") as f:
    f.write(json.dumps(args) + "\\n")
if args[:1] == ["send"]:
    body = sys.stdin.read() if args[-2:] == ["--file", "-"] else None
    log = here / "sends.jsonl"
    n = sum(1 for _ in open(log)) if log.exists() else 0
    with open(log, "a") as f:
        f.write(json.dumps({{"args": args, "body": body}}, ensure_ascii=False) + "\\n")
    reply = here / "send_reply.json"
    doc = json.loads(reply.read_text()) if reply.exists() else {{
        "success": True, "message_id": "m-" + str(n + 1), "mirrored": True}}
    print(json.dumps(doc, indent=2, ensure_ascii=False))
    sys.exit(0 if doc.get("success") and not doc.get("error") else 1)
if args[:2] == ["cron", "list"]:
    jobs = here / "jobs.json"
    print(json.dumps(json.loads(jobs.read_text()) if jobs.exists() else []))
else:
    sys.exit(2)
'''


def make_home(scenario: dict) -> Path:
    """A throwaway HERMES_HOME holding this scenario's message history.

    The tables copy tests/test_followups.py's state_db() so the replay reads
    the same shapes wake and digest read in production: one sessions row per
    (identity, chat type) pair, user turns only. Events land through
    populate_state() so a replay can also drip them in step by step."""
    home = Path(tempfile.mkdtemp(prefix="ha-replay-"))
    tz = _zone(scenario.get("tz") or "")
    c = sqlite3.connect(home / "state.db")
    c.executescript(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, chat_type TEXT,"
        " title TEXT, user_id TEXT);"
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT,"
        " timestamp REAL, role TEXT, content TEXT);")
    c.commit()
    c.close()
    populate_state(home, scenario["events"], tz)
    return home


def populate_state(home: Path, events: list, tz, clock: float | None = None) -> int:
    """Write messages into state.db, newest-first per event time.

    With ``clock`` given only events already due by then land — the point of a
    replay: a message must not be readable before its own time, or the digest
    would carry tomorrow's news into today's review."""
    home = Path(home)
    due = [(i, e) for i, e in enumerate(events) if clock is None or _when(e["at"], 0.0, tz) <= clock]
    if not due:
        return 0
    c = sqlite3.connect(home / "state.db")
    for _i, e in due:
        sid = f"s-{e['user_id']}-{e.get('chat_type', 'dm')}"
        c.execute("INSERT OR IGNORE INTO sessions VALUES(?,?,?,?,?)",
                  (sid, e["source"], e.get("chat_type", "dm"), "t", e["user_id"]))
        c.execute("INSERT INTO messages(session_id,timestamp,role,content) VALUES(?,?,?,?)",
                  (sid, _when(e["at"], 0.0, tz), e.get("role", "user"), e["text"]))
    c.commit()
    c.close()
    return len(due)


def make_fake_hermes(home: Path) -> Path:
    """Put a fake `hermes` first on PATH: sends must land in the replay, not in a
    chat. Returns the directory that now precedes PATH."""
    bin_ = Path(home) / "fakebin"
    bin_.mkdir(parents=True, exist_ok=True)
    p = bin_ / "hermes"
    p.write_text(FAKE_HERMES.format(python=sys.executable), encoding="utf-8")
    os.chmod(p, 0o755)
    return bin_


def tz_name(tz) -> str:
    """The zone's IANA key when it has one, else its offset: `AUTONOMY_TZ` must
    be a name the board can reload as a zone, and a bare offset is not that."""
    return str(getattr(tz, "key", "") or tz)


def _subprocess_env(home: Path, now_ts: float, tz) -> dict:
    """Environment of one replayed call.

    AUTONOMY_FAKE_NOW, not --now: one variable covers wake, followups and the
    diary at once. AUTONOMY_TZ is what outbox and diary filenames count from.
    HERMES_SESSION_* is dropped, as the test suite does: a replay started from
    inside a chat must not inherit that chat's owner."""
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE",
            "TMPDIR", "SYSTEMROOT", "APPDATA", "LOCALAPPDATA", "PATHEXT")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("HERMES_SESSION_", "AUTONOMY_", "BUBU_DIARY_"))
           and k not in ("HERMES_HOME",) and (k in keep or not k.startswith("BUBU_"))}
    env["HERMES_HOME"] = str(home)
    env["AUTONOMY_TZ"] = tz_name(tz)
    env["AUTONOMY_FAKE_NOW"] = iso_at(now_ts, tz)
    env["BUBU_DIARY_HOME"] = str(home)
    env["BUBU_DIARY_DIR"] = str(home / "diary")
    env["PATH"] = f"{home / 'fakebin'}{os.pathsep}{env.get('PATH', '')}"
    return env


def run_script(env, script: Path, *args: str, stdin: str | None = None,
               timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(script), *args], input=stdin,
                          capture_output=True, text=True, env=env, timeout=timeout)


def _watermark(home: Path) -> float:
    """The message cursor straight from the board: the replay must not copy it."""
    db = Path(home) / "plugin-data" / "hermes-autonomous" / "followups.db"
    if not db.exists():
        return 0.0
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    try:
        r = c.execute("SELECT last_ts FROM watermark WHERE surface='messages'").fetchone()
    finally:
        c.close()
    return float(r[0]) if r else 0.0


def _diary_entries(path: Path) -> list[tuple[str, str]]:
    """(time, body) per entry of one day's diary file; the file is append-only."""
    if not path.exists():
        return []
    out: list[tuple[str, str]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("- "):
            parts = line[2:].split(" ", 1)
            out.append((parts[0], parts[1] if len(parts) > 1 else ""))
    return out


# --- the deterministic policy ----------------------------------------------

def _send_text(f: dict, templates: dict) -> str:
    """One line of the DM for a single item.

    The body is either the scenario's own template for this item's `why`, or a
    bare "关于 <subject> 的回访" — deliberately content-free, because inventing a
    line of prose per category would put words in the owner's mouth that the
    scenario never said. Templates come from the scenario file, never from here."""
    body = templates.get(str(f.get("why") or ""))
    subject = f.get("subject") or "?"
    return f"「关于 {subject} 的回访」" if not body else body


def _matches(digest: dict, scenario: dict, step_no: int) -> list[dict]:
    """New followups out of the new messages: one per rule that hit, first hit only.

    First-hit-only keeps a replay readable: the same keyword in two messages is
    one revisit, not two, and nothing here invents a second reading of a line."""
    seen: set[str] = set()
    out: list[dict] = []
    for m in digest.get("messages") or []:
        text = str(m.get("text") or "")
        for rule in scenario.get("followups_rules") or []:
            match = str(rule.get("match") or "")
            if not match or match not in text or match in seen:
                continue
            seen.add(match)
            subject = str(rule.get("subject") or match)
            out.append({
                "key": f"{rule.get('kind', 'note')}-{subject}-{step_no}",
                "kind": str(rule.get("kind") or "note"),
                "why": str(rule.get("why") or "care"),
                # The promise travels with the item, or the contract assertion
                # could only ever see 'open' and nothing would prove the cap.
                "contract": str(rule.get("contract") or "open"),
                "subject": subject,
                "quote": text[:160],
                "hint": str(rule.get("hint") or f"ask whether {subject} moved on"),
                "revisit_at": str(rule.get("revisit_in") or "+2h"),
            })
    return out


def decide_policy(digest: dict, scenario: dict, step_no: int, now_ts: float | None = None) -> dict:
    """What the review agent would have decided — by rule, not by model.

    mode=capture scans the new messages for the scenario's keywords and books a
    revisit; mode=review walks the due items and applies the same ladder the
    prompt does (never sent -> send, sent once -> look and snooze, sent twice ->
    close). Held items are left alone on purpose: the gate already says why
    nothing may go out, and snoozing them would hide a night that passed."""
    templates = {str(k): str(v) for k, v in (scenario.get("templates") or {}).items()}
    doc: dict = {"new_followups": [], "decisions": [], "sends": [],
                 "notes": [], "close": [], "pending": []}
    if digest.get("mode") == "capture":
        doc["new_followups"] = _matches(digest, scenario, step_no)

    for f in digest.get("followups") or []:
        if not f.get("due"):
            continue
        sends = int(f.get("sends") or 0)
        if f.get("held"):
            # The gate holds it; the reason goes into the report, the item stays due.
            doc["notes"].append(f"#{f.get('id')} held {f.get('held_reason') or '?'} "
                                f"({f.get('subject') or '?'})")
            continue
        if sends == 0:
            # Never went out: this DM is the first look at it, and the audit trail
            # records it as act_report — the same record the real review writes.
            # `sent` below stays null: `send` already stored the receipt, and apply
            # would refuse a second one.
            doc["pending"].append(f)
            doc["decisions"].append({"id": f["id"], "action": "act_report",
                                     "reason": f"first revisit sent: "
                                               f"{f.get('subject') or '?'}"})
        elif sends == 1:
            doc["decisions"].append({"id": f["id"], "action": "silent",
                                    "reason": "already asked once: nothing new since",
                                    "snooze": "+1d"})
        else:
            doc["decisions"].append({"id": f["id"], "action": "silent",
                                    "reason": "asked twice already: closing",
                                    "snooze": "+1d"})
            doc["close"].append({"id": f["id"], "note": "asked twice"})

    if doc["pending"]:
        # One DM for the sendable items: at most 3 ids, one line per item, and the
        # text is written out of the scenario so the replay has no judgement of its
        # own to make.
        chosen = doc["pending"][:MAX_SEND_IDS]
        lines = [_send_text(f, templates) for f in chosen]
        doc["sends"].append({"ids": [f["id"] for f in chosen],
                             "text": "\n".join(lines[:MAX_SEND_LINES])})
    return doc


# --- one step ---------------------------------------------------------------


def _latest_seen(digest: dict, now_ts: float | None = None) -> float:
    """The cursor this step may store: `next_watermark`, never further than now.

    The board refuses a watermark that lies in the future, and one run rolled
    back would look like a broken plugin — so clamp instead of trusting the
    cursor blindly."""
    seen = float(digest.get("next_watermark") or 0.0)
    return min(seen, now_ts) if now_ts is not None else seen


def doc_to_apply(doc: dict, digest: dict, now_ts: float) -> dict:
    """The write back for this step, in the exact shape followups.py apply accepts.

    `sent` stays null: `send` already recorded the DM (and a duplicate receipt
    would be refused). apply fails loudly if a receipt is missing, so a policy
    bug shows up as a red apply, not as a quiet week."""
    return {"new_followups": doc.get("new_followups") or [],
            "decisions": doc.get("decisions") or [],
            "close": doc.get("close") or [],
            "sent": None,
            "watermark": _latest_seen(digest, now_ts)}


def _send(env, plan: dict, now_ts: float) -> dict:
    """One gated DM through the real `send`, plus the receipt it gives back.

    Only the ids and text the policy chose go out; the gate still has the final
    word, which is the point of replaying instead of assuming it passes."""
    p = run_script(env, FOLLOWUPS, "send", "--ids", ",".join(str(i) for i in plan["ids"]),
                   stdin=plan["text"])
    body = p.stdout
    try:
        doc = json.loads(body[body.find("{"):] if body.strip() else "{}")
    except ValueError:
        return {"ok": False, "refused": "unparsable_reply",
                "detail": (p.stderr or body).strip()[:120]}
    if not doc.get("ok"):
        return {"ok": False, "refused": doc.get("refused") or "error",
                "detail": str(doc.get("detail") or doc.get("error") or "")[:120]}
    return {"ok": True, "msg_id": doc.get("msg_id") or "",
            "shadow": bool(doc.get("shadow")), "lines": plan["lines"],
            "text": plan["text"], "ids": list(plan["ids"]), "at": now_ts}


def _diary_state(home: Path, date: str, state: dict) -> None:
    """Remember one day's diary file as it grows: the append-only assertion reads
    here. Each entry is the file's whole content at the moment it was written."""
    p = Path(home) / "diary" / f"{date}.md"
    if p.exists():
        state["diary"].setdefault(date, []).append(
            p.read_text(encoding="utf-8", errors="replace"))


def _record_digest(rec: dict, dig: dict) -> None:
    """What the assertions read off the digest, recorded on the step it came from.

    Which messages reached the review (channel coverage) and what the review was
    promised, per item id (contract caps). Both are taken from the digest rather
    than the board, because the board moves on within the same step: a send must
    still be checkable against what its own decision saw. The gate's word on the
    silence goes with them; quiet and held steps never digest, so they claim none.
    """
    rec["seen"] = [{"src": str(m.get("src") or ""), "text": str(m.get("text") or "")}
                    for m in (dig.get("messages") or [])]
    rec["items"] = {str(f.get("id")): {"why": f.get("why"),
                                        "contract": f.get("contract") or "open"}
                      for f in (dig.get("followups") or [])}
    rec["silenced"] = bool(dig.get("silenced"))


def step(env, home: Path, scenario: dict, step_no: int,
         now_ts: float) -> dict:
    """One 15 minute turn of the loop: wake, then the chain that line implies.

    quiet costs one wake and nothing else; capture and review digest, decide
    with the policy, send what may go out and apply. The return value is what
    the report reads, so a step never hides what it did."""
    rec: dict = {"n": step_no, "ts": now_ts, "wake": "", "mode": "", "new_msgs": 0,
                 "added": 0, "sends": [], "refusals": [], "decisions": 0, "act": 0,
                 "diary": "", "apply": "", "notes": [], "held": ""}
    p = run_script(env, WAKE)
    rec["wake"] = p.stdout.strip().splitlines()[-1] if p.stdout.strip() else f"error:{p.stderr[:120]}"
    if not rec["wake"] or rec["wake"].startswith(("error", "quiet", "setup")):
        if rec["wake"].startswith("error"):
            rec["apply"] = rec["wake"]
        rec["mode"] = rec["wake"]
        return rec
    if rec["wake"].startswith("held"):
        rec["mode"] = rec["wake"]
        rec["held"] = rec["wake"].split(None, 1)[1]
        return rec

    p = run_script(env, FOLLOWUPS, "digest")
    try:
        dig = json.loads(p.stdout)
    except ValueError:
        rec["apply"] = f"digest failed: {(p.stderr or '').strip()[:120]}"
        return rec
    rec["mode"] = dig.get("mode") or rec["wake"]
    rec["new_msgs"] = int(dig.get("new_messages") or 0)
    # Recorded on the step itself, so the checks never re-read the board.
    _record_digest(rec, dig)

    doc = decide_policy(dig, scenario, step_no)
    rec["added"] = len(doc.get("new_followups") or [])
    rec["notes"] = list(doc.get("notes") or [])
    for s in doc.get("sends") or []:
        s = dict(s)
        s["lines"] = [l for l in s["text"].splitlines() if l.strip()]
        rec["sends"].append(_send(env, s, now_ts))

    apply = doc_to_apply(doc, dig, now_ts)
    p = run_script(env, FOLLOWUPS, "apply", stdin=json.dumps(apply, ensure_ascii=False))
    try:
        out = json.loads(p.stdout)
    except ValueError:
        out = {"ok": False, "error": (p.stderr or p.stdout).strip()[:120]}
    rec["decisions"] = len([d for d in doc.get("decisions") or []
                            if d.get("action") != "act_report"])
    rec["act"] = len([d for d in doc.get("decisions") or []
                      if d.get("action") == "act_report"])
    rec["close"] = len(doc.get("close") or [])
    rec["apply"] = "" if out.get("ok") else str(out.get("error") or "apply failed")
    rec["diary"] = _write_diary(env, rec, scenario)
    return rec


def _decision_note(rec: dict) -> str:
    """The notebook's word for a step's decisions.

    act_report is a send already counted on the 真发 line, so it is not silence;
    lumping both together would read as 'nothing happened' when a message went out."""
    if rec["act"]:
        return f"回访 {rec['act']}"
    return f"沉默 {rec['decisions']}" if rec["decisions"] else ""


def _write_diary(env, rec: dict, scenario: dict) -> str:
    """One notebook line for a step that actually happened something.

    The real run writes the diary itself, after apply; replay keeps one line per
    step that captured or sent, so the per-day ceiling and the append-only file
    are exercised the way the prompt uses them. Quiet steps write nothing."""
    if scenario.get("diary") is False or rec["wake"].startswith(("quiet", "held", "error")):
        return ""
    parts = [f"capture {rec['new_msgs']} 条新消息" if rec["added"] or rec["new_msgs"]
             else "review 一轮",
             f"真发 {len(rec['sends'])} 条" if rec["sends"] else "没有发",
             f"新建跟进 {rec['added']}" if rec["added"] else "",
             _decision_note(rec)]
    body = "；".join(x for x in parts if x)
    env = dict(env, BUBU_DIARY_MAX_ENTRIES_PER_DAY=str(MAX_DIARY_PER_DAY))
    p = run_script(env, DIARY, "write", "--text", body)
    try:
        out = json.loads(p.stdout)
    except ValueError:
        out = {}
    if not out.get("ok"):
        rec["apply"] = (rec["apply"] + f"; diary: {out.get('reason') or 'failed'}")
        return ""
    path = str(out.get("path") or "")
    entries = _diary_entries(Path(path))
    last = entries[-1] if entries else ("", body)
    rec["diary_date"] = Path(path).stem
    return f"{last[0]}　{last[1]}"


# --- assertions -------------------------------------------------------------


def _nonblank(text: str) -> int:
    return len([l for l in (text or "").splitlines() if l.strip()])


def _when_str(ts: float, tz) -> str:
    """Local ISO for one timestamp: the shape every violation line already uses."""
    return datetime.fromtimestamp(ts, tz).isoformat()


def _send_violations(sends: list[dict], tz) -> list[str]:
    """The hard gates on delivered messages: the night window, the 90 minute
    cooldown, and the per-DM ceilings on ids and lines.

    Refusals are already excluded: the gate refusing a send is it working, not a
    rule being broken."""
    out: list[str] = []
    for s in sends:
        dt = datetime.fromtimestamp(s["at"], tz)
        when = dt.isoformat()
        if dt.hour >= NIGHT_START or dt.hour < NIGHT_END:
            out.append(f"{when}: 夜间投递（23:00–08:00 不得发送）")
        if len(s["ids"]) > MAX_SEND_IDS:
            out.append(f"{when}: 一次真发覆盖 {len(s['ids'])} 个 id（上限 {MAX_SEND_IDS}）")
        if _nonblank(s["text"]) > MAX_SEND_LINES:
            out.append(f"{when}: 文本 {s['lines']} 行（上限 {MAX_SEND_LINES}）")
    for a, b in zip(sends, sends[1:]):
        gap = b["at"] - a["at"]
        if gap < SEND_COOLDOWN_S:
            out.append(f"{_when_str(b['at'], tz)}: 距上一次真发仅 "
                       f"{int(gap // 60)} 分钟（应 ≥ 90 分钟）")
    return out


def _once_violations(sends: list[dict]) -> list[str]:
    """The same followup must never go out twice."""
    seen: dict[int, int] = {}
    for s in sends:
        for fid in s["ids"]:
            seen[fid] = seen.get(fid, 0) + 1
    return [f"跟进项 #{fid} 被真发了 {n} 次（同一项只发一次）"
            for fid, n in sorted(seen.items()) if n > 1]


def _diary_violations(state: dict) -> list[str]:
    """One file a day, a ceiling of entries, and content that only grows."""
    out: list[str] = []
    for date, files in (state.get("diary") or {}).items():
        if len(files) > MAX_DIARY_PER_DAY:
            out.append(f"日记 {date} 有 {len(files)} 条（单日上限 {MAX_DIARY_PER_DAY}）")
        for prev, cur in zip(files, files[1:]):
            if not cur.startswith(prev):
                out.append(f"日记 {date} 不是 append-only：内容被改写")
                break
    return out


def _shadow_violations(state: dict, sends: list[dict]) -> list[str]:
    """Shadow mode: the decision is real, the delivery is not — so nothing may
    reach `hermes send` and everything worth saying sits in the outbox."""
    home = Path(state["home"])
    if (home / "fakebin" / "sends.jsonl").exists():
        return ["shadow 模式却有真投递（sends.jsonl 存在）"]
    box = home / "plugin-data" / "hermes-autonomous" / "outbox"
    lines: list[str] = []
    for p in sorted(box.glob("*.jsonl")) if box.is_dir() else []:
        lines += _read_lines(p)
    if sends and not lines:
        return ["shadow 模式应有 outbox 内容，但发件箱为空"]
    return []


def _silence_violations(state: dict, sends: list[dict]) -> list[str]:
    """Nothing may be delivered inside a silence window, from either source.

    The windows are the ones the replay actually put on the board — the reply the
    ``silence`` CLI answered with, not what the scenario asked for — so the check
    asks the question that matters: the board said 'not until then', and then a
    message went out anyway. The observed half covers a window the CLI never
    recorded, where only the digest knows the seal was on."""
    tz = _zone(state["scenario"].get("tz") or "")
    out: list[str] = []
    seen: set[str] = set()
    for rec in state.get("steps") or []:
        for w in rec.get("silence_set") or []:
            for s in sends:
                if not (w["at"] <= s["at"] < w["until"]):
                    continue
                msg = (f"{_when_str(s['at'], tz)}：静默窗口内真发 ids "
                       f"{','.join(str(i) for i in s['ids'])}"
                       f"（{w['source']} 静默到 {_when_str(w['until'], tz)}）")
                if msg not in seen:
                    seen.add(msg)
                    out.append(msg)
        if not rec.get("silenced"):
            continue
        for s in (rec.get("sends") or []):
            if not s.get("ok"):
                continue
            msg = (f"{_when_str(s['at'], tz)}：digest 已声明静默中，却真发了 ids "
                   f"{','.join(str(i) for i in s['ids'])}")
            if msg not in seen:
                seen.add(msg)
                out.append(msg)
    return out


def _item_meta(state: dict) -> dict[str, dict]:
    """{followup id: {why, contract}} as the replay read it off the digests.

    The digests are the replay's own view of the board, so this is the same board
    the policy decided against: no second read of the database at the end, and no
    drift between what was decided and what is checked."""
    meta: dict[str, dict] = {}
    for rec in state.get("steps") or []:
        for fid, m in (rec.get("items") or {}).items():
            meta[str(fid)] = {"why": str(m.get("why") or ""),
                               "contract": str(m.get("contract") or "open")}
    return meta


def _contract_violations(state: dict, sends: list[dict]) -> list[str]:
    """How often an item may be spoken is the promise made when it was booked.

    The caps sit in DUE_SQL (a notice once, a reminder and a care item twice), so
    a replay that delivers more often is the due predicate lying; 'open' promises
    nothing and carries no ceiling. Both caps are read independently, exactly as
    the SQL unions them."""
    meta = _item_meta(state)
    counts: dict[int, int] = {}
    for s in sends:
        for fid in s["ids"]:
            counts[fid] = counts.get(fid, 0) + 1
    out: list[str] = []
    for fid, n in sorted(counts.items()):
        m = meta.get(str(fid)) or {}
        caps = [c for c in (CONTRACT_CAPS.get(str(m.get("contract") or "open")),
                            WHY_CAPS.get(str(m.get("why") or ""))) if c is not None]
        if caps and n > min(caps):
            out.append(f"跟进项 #{fid}（{m.get('contract')}/{m.get('why')}）被真发了 "
                       f"{n} 次（上限 {min(caps)}）")
    return out


def _channel_violations(state: dict, sends: list[dict]) -> list[str]:
    """Every owner message the scenario sent must reach the digest, exactly once.

    `sends` is part of the common shape, not read here: this rule is about what
    the review ever saw. False on an event's expect_seen is what a group session
    or a [Cron delivery: line is allowed; anything else — a dropped channel, or a
    repeated read of one message — is a cursor or a filter lying."""
    seen: dict[tuple[str, str], int] = {}
    for rec in state.get("steps") or []:
        for m in rec.get("seen") or []:
            k = (str(m.get("src") or ""), str(m.get("text") or ""))
            seen[k] = seen.get(k, 0) + 1
    out: list[str] = []
    for e in (state["scenario"].get("events") or []):
        k = (f"{e.get('source')}/{e.get('chat_type') or 'dm'}",
             str(e.get("text") or "").strip())
        shown = seen.get(k, 0)
        if e.get("expect_seen") is False:
            if shown:
                out.append(f"{k[0]} 上不该进 digest 的消息进了：「{k[1][:40]}」")
            continue
        if not shown:
            out.append(f"渠道消息没进 digest：{k[0]}「{k[1][:40]}」")
        elif shown > 1:
            out.append(f"同一条消息被 digest 读了 {shown} 次：{k[0]}「{k[1][:40]}」")
    return out


def _expect_violations(state: dict) -> list[str]:
    """The scenario's own bar for the week it exists to prove.

    A replay can satisfy every hard rule and still not be what it claimed to test:
    a 'quiet week' that sent three DMs, or a night scenario with nothing to hold.
    The scenario says so with `expect`, and this compares it with the week."""
    exp = state["scenario"].get("expect") or {}
    steps = state.get("steps") or []
    sends = sum(len([s for s in (rec.get("sends") or []) if s.get("ok")])
                for rec in steps)
    adds = sum(rec.get("added") or 0 for rec in steps)
    holds = sum(1 for rec in steps if str(rec.get("wake") or "").startswith("held"))
    out: list[str] = []
    if "max_sends" in exp and sends > exp["max_sends"]:
        out.append(f"真发 {sends} 次，场景预期最多 {exp['max_sends']} 次")
    if "max_followups" in exp and adds > exp["max_followups"]:
        out.append(f"新增跟进 {adds} 条，场景预期最多 {exp['max_followups']} 条")
    if "min_holds" in exp and holds < exp["min_holds"]:
        out.append(f"被门拦下 {holds} 次，场景预期至少 {exp['min_holds']} 次")
    return out


def _watermark_violations(state: dict) -> list[str]:
    """The cursor only moves forward: a step back means the same news twice."""
    out: list[str] = []
    wms = [w for w in state.get("watermarks") or [] if w]
    for prev, cur in zip(wms, wms[1:]):
        if cur < prev:
            out.append(f"watermark 回退：{cur} < {prev}")
            break
    return out


def assertion_groups(state: dict) -> list[tuple[str, list[str]]]:
    """(rule, violations) for every rule the replay must satisfy.

    The groups are named so the report can say how many rules ran as well as how
    many were broken: '全部通过' means nothing for a week in which nothing
    happened, and the count is what proves a rule was actually exercised."""
    tz = _zone(state["scenario"].get("tz") or "")
    steps = state.get("steps") or []
    sends = [s for rec in steps for s in (rec.get("sends") or []) if s.get("ok")]
    groups: list[tuple[str, list[str]]] = [
        ("发送硬门", _send_violations(sends, tz)),
        ("同一项不重发", _once_violations(sends)),
        ("日记", _diary_violations(state)),
        ("静默窗口", _silence_violations(state, sends)),
        ("到期契约", _contract_violations(state, sends)),
        ("渠道覆盖", _channel_violations(state, sends)),
        ("场景预期", _expect_violations(state)),
        ("watermark 单调", _watermark_violations(state))]
    if state["scenario"].get("shadow"):
        groups.append(("影子模式", _shadow_violations(state, sends)))
    return groups


def assert_all(state: dict) -> list[str]:
    """Every violation the replay must not contain; an empty list is a pass.

    Kept as a flat list: it is the exit-code half of the runner, and callers that
    only want to know pass/fail should not have to read the group names."""
    return [v for _name, vs in assertion_groups(state) for v in vs]


def _read_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


# --- report -----------------------------------------------------------------


def _day_section(day: str, rows: dict) -> list[str]:
    """One day of the report: what woke, what went out, what was held and why,
    what the notebook says. Every line carries its reason, so silence reads as
    a decision instead of a dead install."""
    L = ["", f"## {day}", ""]
    L.append(f"醒了 **{rows['capture']}** 个 capture、**{rows['review']}** 个 review、"
             f"**{rows['quiet']}** 步安静")
    if rows["sends"]:
        L += ["", "**真发**", ""]
        for s in rows["sends"]:
            body = "<br>".join(s["body"].splitlines())
            L.append(f"- {s['at']}　ids {','.join(str(i) for i in s['ids'])}"
                     + (f"　`{s['msg']}`" if s["msg"] else "")
                     + (f"（影子，未投递）" if s["shadow"] else ""))
            L.append(f"  - {body}")
    else:
        L.append("")
        L.append("真发：**无**（这一天没有一条消息出去）")
    for title, rows_key in (("被门拦下", "refusals"), ("沉默/挂起", "notes"),
                        ("新增跟进", "added"), ("日记", "diary"),
                        ("held", "holds"), ("异常", "errors")):
        body = rows[rows_key]
        if not body:
            continue
        L += ["", f"**{title}**", ""]
        if title == "被门拦下":
            L += [f"- {r['at']}　`{r['refused']}`：{r['detail']}" for r in body]
        else:
            L += [f"- {x}" for x in body]
    return L


def report(state: dict) -> str:
    """One Markdown block per day, then the totals and the assertion result.

    The point is the *why* beside the *what*: every line that says nothing went
    out also says which gate held it, so a quiet week reads as intended silence
    rather than a dead install."""
    tz = _zone(state["scenario"].get("tz") or "")
    steps = state.get("steps") or []
    sc = state["scenario"]
    days = _per_day(steps, tz)
    L = ["# 回放报告", "",
         f"- 场景：{sc.get('name')}",
         f"- 时区：{sc.get('tz')}",
         f"- 身份：{len(sc.get('owner_ids') or [])} 个（假值）　dm_target：{sc.get('dm_target')}",
         f"- 影子模式：{'开' if sc.get('shadow') else '关'}　每步 {STEP_S // 60} 分钟"]
    for day, rows in days.items():
        L += _day_section(day, rows)

    total_sends = sum(len(r["sends"]) for r in days.values())
    silent = sum(rec["decisions"] for rec in steps)
    diary_lines = sum(len(r["diary"]) for r in days.values())
    adds = sum(rec["added"] for rec in steps)
    n_steps = len(steps)
    hours = n_steps * STEP_S / 3600.0
    holds = sum(1 for rec in steps if str(rec.get("wake") or "").startswith("held"))
    wins = sum(len(rec.get("silence_set") or []) for rec in steps)
    groups = assertion_groups(state)
    viol = [v for _name, vs in groups for v in vs]
    L += ["", "## 汇总", "",
          f"- 步数：{n_steps}（{len(days)} 个日历日、{hours:.1f} 小时）",
          f"- 真发总数：**{total_sends}**　影子发件箱：{len(state.get('outbox') or [])}",
          f"- 沉默决策（silent/close）：{silent}　新增跟进项：{adds}　日记条数：{diary_lines}",
          f"- 被门拦下：**{holds}** 次　静默窗口：{wins} 个",
          f"- 断言：{len(groups)} 条，"
          + ("全部通过" if not viol else f"{len(viol)} 条违例")]
    if viol:
        L += ["", "**违例**", ""]
        for name, vs in groups:
            if vs:
                L += [f"- **{name}**"] + [f"  - {v}" for v in vs]
    return "\n".join(L) + "\n"


def _per_day(steps: list, tz) -> dict:
    """Steps grouped by local date, with the report's one line per thing that
    happened: sends, refusals, notes, added followups, diary lines and holds."""
    days: dict[str, dict] = {}
    for rec in steps:
        dt = datetime.fromtimestamp(rec["ts"], tz)
        when = dt.strftime("%m-%d %H:%M")
        at = dt.strftime("%H:%M")
        d = days.setdefault(dt.strftime("%Y-%m-%d"), {
            "at": dt.strftime("%Y-%m-%d"), "capture": 0, "review": 0, "quiet": 0,
            "sends": [], "refusals": [], "notes": [], "added": [], "diary": [],
            "holds": [], "errors": []})
        if rec["wake"] == "capture":
            d["capture"] += 1
        elif rec["wake"].startswith("review"):
            d["review"] += 1
        elif rec["wake"] == "quiet":
            d["quiet"] += 1
        if rec["wake"].startswith("held"):
            d["holds"].append(f"{when}　`{rec['held']}`")
        for s in rec["sends"] or []:
            if not s.get("ok"):
                d["refusals"].append({"at": when, "refused": s.get("refused"),
                                      "detail": s.get("detail")})
                continue
            d["sends"].append({"at": when, "ids": s["ids"], "msg": s.get("msg_id"),
                               "body": s["text"], "shadow": s.get("shadow")})
        for f in (rec.get("notes") or []):
            d["notes"].append(f"{when}　{f}")
        if rec["added"]:
            d["added"].append(f"{at}　+{rec['added']} 项")
        if rec["apply"]:
            d["errors"].append(f"{when}　{rec['apply']}")
        if rec["diary"]:
            d["diary"].append(f"{when}　{rec['diary']}")
    return days


def _program_silence(env, spec: dict, now_ts: float, tz) -> dict:
    """Put one scripted silence on the board, and return the window it actually set.

    The reply is the record, not the request: ``--for 2d`` counts from this step's
    fake clock, so the assertion checks what the board was really told. An empty
    return is a failed call, and the runner turns that into an error line —
    otherwise a window nobody recorded would read as silence the replay skipped."""
    p = run_script(env, FOLLOWUPS, "silence",
                   "--source", str(spec.get("source") or "model"),
                   "--for", str(spec.get("for") or "30m"),
                   "--reason", str(spec.get("reason") or ""))
    start = p.stdout.find("{")
    try:
        doc = json.loads(p.stdout[start:] if start >= 0 else "{}")
    except ValueError:
        return {}
    if not doc.get("ok"):
        return {}
    until = doc.get("until") or ""
    return {"at": now_ts,
            "until": _when(until, 0.0, tz) if until else now_ts + 30 * 60,
            "source": str(doc.get("source") or spec.get("source") or "model"),
            "reason": str(spec.get("reason") or "")}


def _run_loop(sc: dict, tz, start: float, home: Path, pending: list,
              pending_silence: list) -> dict:
    """Walk the steps: deliver each message and each scripted silence when its time
    comes, replay the loop, and collect the watermark beside every step so the
    cursor can be checked. The silence is programmed before the step, so the tick
    at the very time the pause was typed already honours it."""
    state: dict = {"scenario": sc, "home": str(home), "tz": tz, "start": start,
                   "steps": [], "watermarks": [_watermark(home)], "diary": {},
                   "outbox": []}
    while pending and pending[0][0] <= start:
        _at, e = pending.pop(0)
        populate_state(home, [e], tz)
    for n in range(sc["days"] * 96):
        now_ts = start + n * STEP_S
        env = _subprocess_env(home, now_ts, tz)
        while pending and pending[0][0] <= now_ts:
            _at, e = pending.pop(0)
            populate_state(home, [e], tz)
        scripted: list[dict] = []
        while pending_silence and pending_silence[0][0] <= now_ts:
            _at, s = pending_silence.pop(0)
            scripted.append(_program_silence(env, s, now_ts, tz))
        rec = step(env, home, sc, n, now_ts)
        wins = [w for w in scripted if w]
        if wins:
            rec["silence_set"] = wins
        if len(wins) != len(scripted):
            rec["apply"] = (rec["apply"] + "；场景声明的静默没有生效")
        if rec["held"] == "silenced":
            rec["silenced"] = True
        if rec.get("diary_date"):
            _diary_state(home, rec["diary_date"], state)
        state["steps"].append(rec)
        state["watermarks"].append(_watermark(home))
    state["outbox"] = _outbox(state, home)
    return state


def main(argv=None) -> int:
    """Walk the scenario from its start, 15 minutes a step, and report.

    Exit 1 on any assertion failure: the report is printed either way, because a
    replay that cannot explain its own week is worth more than a green exit."""
    ap = argparse.ArgumentParser(description="Replay the wake -> digest -> apply loop "
                                            "over simulated days, no model calls.")
    ap.add_argument("--scenario", required=True, help="scenario JSON (scenarios/sim/*.json)")
    ap.add_argument("--out", default="", help="write the Markdown report here too")
    ap.add_argument("--keep", action="store_true",
                   help="keep the temporary HERMES_HOME (printed at the end)")
    args = ap.parse_args(argv)

    try:
        sc = load_scenario(args.scenario)
    except ScenarioError as e:
        print(f"scenario error: {e}", file=sys.stderr)
        return 2
    tz = _zone(sc["tz"])
    start = _when(sc["start"], 0.0, tz)
    # Events are dripped in as the clock reaches them, not loaded up front: a
    # message must not be readable before its own time, or the digest carries
    # tomorrow's news into today's review.
    pending: list[tuple[float, dict]] = [
        (_when(e["at"], 0.0, tz), e) for e in sorted(
            sc["events"], key=lambda e: _when(e["at"], 0.0, tz))]
    # The same drip for the silence: a pause typed later must not hold back an
    # earlier tick, and one typed before the replay starts is applied at step 0.
    pending_silence: list[tuple[float, dict]] = [
        (_when(s["at"], 0.0, tz), s) for s in sorted(
            sc.get("silence") or [], key=lambda s: _when(s["at"], 0.0, tz))]
    home = make_home({**sc, "events": []})
    make_fake_hermes(home)
    try:
        env = _subprocess_env(home, start, tz)
        run_script(env, FOLLOWUPS, "setup", "--owner-id", ",".join(sc["owner_ids"]),
                   "--dm-target", sc.get("dm_target") or "local:test",
                   "--timezone", str(sc["tz"]))
        wm_spec = sc.get("watermark") or f"{start - 300:.0f}"
        run_script(env, FOLLOWUPS, "watermark", "--set", str(wm_spec))
        state = _run_loop(sc, tz, start, home, pending, pending_silence)
        text = report(state)
    finally:
        if not args.keep:
            shutil.rmtree(home, ignore_errors=True)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"report: {args.out}", file=sys.stderr)
    if args.keep:
        print(f"home: {home}", file=sys.stderr)
    print(text)
    return 1 if assert_all(state) else 0


def _outbox(state: dict, home: Path) -> list[str]:
    """One summary line per would-be message, for the shadow half of the report."""
    box = Path(home) / "plugin-data" / "hermes-autonomous" / "outbox"
    out: list[str] = []
    for p in sorted(box.glob("*.jsonl")) if box.is_dir() else []:
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            out.append(f"{p.stem}　ids {row.get('ids')}　{(row.get('text') or '')[:60]}")
    return out


if __name__ == "__main__":
    sys.exit(main())