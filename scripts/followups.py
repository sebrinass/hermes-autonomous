#!/usr/bin/env python3
"""Follow-up store + digest for the proactivity layer.

A "followup" is not an unfinished task — it is a moment worth coming back to.
It can be purely emotional (ask how the sore throat is), purely practical
(the trip is tomorrow, it will rain), or speculative (the NFT minted last
night — check the floor).

Subcommands
-----------
digest [--hours N]     JSON for the review agent: new messages + active followups
send --ids 12,15       DM the owner (body on stdin) if the send gate allows it; records the receipt
add ...                create a followup
list [--all]           show followups
due [--at ISO]         only those whose revisit_at has arrived
checked ID [--snooze ISO]  mark "already looked at it"; optional next revisit
close ID [--note S]    retire it for good
watermark [--set ISO]  read or set the message cursor
apply [--file F]       write back a whole review run (JSON, stdin by default) in one transaction
why                    muted categories + decisions of the last 5 runs (read-only)
log                    one line per recent review run (read-only)
doctor [--fix] [--json]  check settings + this plugin's cron job; --fix edits the job in place
silence [--for 2h]       set / extend / clear the silence (no DM may go out until then)
shadow                   is shadow mode on? {"on": true|false}; setup --shadow / --no-shadow switches it
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# silence.py is stdlib-only and imports nothing from here, so the whole plugin
# (send gate, wake line, chat command, tool) can share one silence state.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import silence  # noqa: E402


def local_tz():
    """Timezone: explicit setting > AUTONOMY_TZ > system local. Never hardcode a zone."""
    name = os.environ.get("AUTONOMY_TZ") or ""
    try:
        name = name or (load_settings() or {}).get("timezone") or ""
    except Exception:
        name = name or ""
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(str(name))
        except Exception:
            pass
    return datetime.now().astimezone().tzinfo or timezone.utc


MAX_MSG_CHARS = 1200
MAX_MESSAGES = 250
MAX_SENT_TEXT = 1200        # stored
MAX_SENT_TEXT_DIGEST = 300  # shown to the review agent

# Who owns this install lives in settings.json (or AUTONOMY_OWNER_ID), never in
# the repo: only the owner's own sessions are read (DM only unless include_groups).
# owner_id may list one identity per channel, comma-separated: the same person is
# a different sessions.user_id on the app, WeChat, QQ, ...
SETTINGS_KEYS = ("owner_id", "dm_target")


def settings_path() -> Path:
    return db_path().parent / "settings.json"


def load_settings() -> dict:
    p = settings_path()
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def setting(key: str, env: str) -> str:
    val = os.environ.get(env) or (load_settings() or {}).get(key) or ""
    if not val:
        raise SystemExit(
            f"not configured: {key}. Run: followups.py setup --owner-id <telegram_user_id> "
            f"--dm-target telegram:<chat_id>  (or set {env})")
    return str(val)


def _is_night(now: float | None = None) -> bool:
    hour = datetime.fromtimestamp(_now() if now is None else now, local_tz()).hour
    return hour < 8 or hour >= 23


def owner_id() -> str:
    return setting("owner_id", "AUTONOMY_OWNER_ID")


def owner_ids() -> list[str]:
    """Every identity that belongs to the owner, in order.

    Hermes stores a different sessions.user_id per channel (app uid:1000, a WeChat
    openid, a QQ uin, ...), so ``owner_id`` may be a comma-separated list. Spaces
    around each id and empty segments are ignored, duplicates collapse. A single id
    parses to a one-element list, so old installs behave exactly as before; an
    unconfigured owner still raises SystemExit (via owner_id())."""
    raw = owner_id()
    ids: list[str] = []
    for part in raw.split(","):
        part = part.strip()
        if part and part not in ids:
            ids.append(part)
    # Only separators/whitespace: keep the old "matches no session" behavior
    # rather than building an invalid empty IN ().
    return ids or [raw]


def chat_types() -> tuple[str, ...]:
    """DM sessions only, unless setup --include-groups: in a group, other members'
    messages land in the owner's session too, so reading groups is opt-in. Discord
    (and Slack) threads are group-like — several members can post in one thread, and
    Hermes records them as chat_type='thread' — so they follow the same switch
    instead of adding a third flag that would only be forgotten. Same for 'forum'
    (Telegram forum-group topics) and 'channel': every non-DM chat_type Hermes
    records is multi-member. (A Telegram private-chat topic stays 'dm'.)"""
    if (load_settings() or {}).get("include_groups") is True:
        return ("dm", "group", "thread", "forum", "channel")
    return ("dm",)


def dev_log() -> bool:
    """Developer log as the run's final reply: opt-in (setup --dev-log). The cron job
    delivers that reply to a chat, so on by default it spams real users every 15 min."""
    return (load_settings() or {}).get("dev_log") is True


def silence_tool() -> bool:
    """Whether the review agent gets the ``stay_silent`` tool. Opt-in is off here,
    not the silence itself: the CLI (``followups.py silence``) always works, and an
    owner who types ``/followups pause`` is never blocked by this flag."""
    env = os.environ.get("AUTONOMY_SILENCE_TOOL", "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True
    return (load_settings() or {}).get("silence_tool") is not False


def dm_target() -> str:
    return setting("dm_target", "AUTONOMY_DM_TARGET")


def shadow_on() -> bool:
    """Shadow mode: the whole decision path runs, but nothing is delivered — the
    messages would-be sent go to outbox/ instead. settings.shadow (setup --shadow)
    decides; AUTONOMY_SHADOW overrides it either way, so a test container can flip
    an install on or off without editing its settings."""
    env = os.environ.get("AUTONOMY_SHADOW", "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True
    return (load_settings() or {}).get("shadow") is True


NOISE = (
    "[CONTEXT COMPACTION",
    "[INTERNAL NOTIFICATION",
    "[ASYNC DELEGATION",
    "[OUT-OF-BAND USER MESSAGE",
    # Background-process notices are stored as role=user in the owner's DM, so
    # without these the gate counts them as the owner speaking and wakes the
    # agent to find "no user messages" — which then posts a log that wakes it
    # again. Self-feeding wakeups, one per finished background job.
    "[IMPORTANT:",
    "Background process ",
)

# --- the clock --------------------------------------------------------------
# The hard part to test is what happens across days: the night window, the 90
# minute cooldown, a revisit coming due, a diary with one file a day. On a real
# install that means waiting days; a replay wants to walk them in seconds. So
# every "what time is it" goes through _now() instead of the wall clock, and
# --now / AUTONOMY_FAKE_NOW stand in for it. Nothing else here may read the real
# clock, or a replay would mix the two.

_RELATIVE = re.compile(r"^[+-](\d+(?:\.\d+)?)\s*([smhd])$")

# Set by main() from --now; None means the environment, then the real clock.
_NOW_OVERRIDE: float | None = None
# True only while _now() resolves the environment's own spec, so that spec's
# offsets count from the real clock: there is no fake clock yet to count from.
_NOW_RESOLVING_ENV = False
# One parsed spec is good for the whole process: the clock must not drift between
# two calls inside one run, or digest would report another now than send would.
_CLOCK_CACHE: dict = {}


def _spec_base() -> float:
    """What a relative spec counts from: the clock in force, or the real clock
    while the environment's own spec is being resolved."""
    return _wall() if _NOW_RESOLVING_ENV else _now()


def _parse_spec(spec: str) -> float:
    """A time spec to epoch seconds: 'now', an ISO time (naive = local zone),
    a POSIX epoch, or an offset from now (+3h, -90m, +2d).

    Raises SystemExit naming the bad spec: silently falling back to the real
    clock would replay the wrong week, and nothing would say why."""
    text = (spec or "").strip()
    if not text:
        raise SystemExit("empty time spec: give 'now', an ISO time, an epoch or an "
                         "offset like +3h / -90m / +2d")
    base = _spec_base()
    if text.lower() == "now":
        return base
    m = _RELATIVE.match(text)
    if m:
        seconds = float(m.group(1)) * {"s": 1.0, "m": 60.0, "h": 3600.0,
                                       "d": 86400.0}[m.group(2)]
        return base + (seconds if text[0] == "+" else -seconds)
    if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        return float(text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise SystemExit(f"cannot read {spec!r} as a time: give 'now', an ISO time, "
                         "an epoch or an offset like +3h / -90m / +2d") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=local_tz())
    return parsed.timestamp()


def _wall() -> float:
    """The real wall clock. Only the fake-clock plumbing may call this.

    Everything else goes through _now(), or a replay would mix the two."""
    return time.time()


def _now() -> float:
    """Current time, or the fake clock: AUTONOMY_FAKE_NOW, then --now (main sets it).

    Replay needs to walk days of state in seconds; everything that asks "what time
    is it" must ask this, never the wall clock directly, or a replay would mix the
    two. A spec the environment gives is resolved against the real clock once, then
    cached, because at that moment nothing else is known yet."""
    if _NOW_OVERRIDE is not None:
        return _NOW_OVERRIDE
    raw = os.environ.get("AUTONOMY_FAKE_NOW", "").strip()
    if raw:
        if raw not in _CLOCK_CACHE:
            global _NOW_RESOLVING_ENV
            _NOW_RESOLVING_ENV = True
            try:
                _CLOCK_CACHE[raw] = _parse_spec(raw)
            finally:
                _NOW_RESOLVING_ENV = False
        return _CLOCK_CACHE[raw]
    return _wall()


def db_path() -> Path:
    home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    p = Path(home) / "plugin-data" / "hermes-autonomous"
    p.mkdir(parents=True, exist_ok=True)
    return p / "followups.db"


def connect() -> sqlite3.Connection:
    path = db_path()
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    # The board holds quotes from private chats: owner-only, new or pre-existing.
    if path.exists() and (path.stat().st_mode & 0o777) != 0o600:
        os.chmod(path, 0o600)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS followups (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          key TEXT UNIQUE,
          kind TEXT, why TEXT,
          subject TEXT, quote TEXT,
          hint TEXT,
          revisit_at REAL,
          status TEXT DEFAULT 'active',
          checks INTEGER DEFAULT 0,
          last_checked REAL,
          note TEXT,
          created_at REAL,
          contract TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS watermark (surface TEXT PRIMARY KEY, last_ts REAL);
        CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS log (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          run_at REAL, kind TEXT, payload TEXT
        );
        """
    )
    # Migration: older DBs lack the delivery/outcome columns. `hermes send` mirrors the
    # text into the chat's session, but which followup it was for lives only here.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(followups)")}
    # sends / sent_text: how many times it actually went out and what was said last,
    # so the review can tell "sent once already" from "never sent". `checks` counts
    # silent looks and sends alike and cannot answer that.
    for name, decl in (("sent_at", "REAL"), ("sent_msg_id", "TEXT"), ("outcome", "TEXT"),
                       ("sends", "INTEGER NOT NULL DEFAULT 0"),
                       ("sent_text", "TEXT NOT NULL DEFAULT ''"),
                       # How often it may be spoken. Empty means "open": the old
                       # behaviour, so a board migrated from an older version keeps
                       # exactly the rules it had and nothing starts being capped.
                       ("contract", "TEXT NOT NULL DEFAULT ''")):
        if name not in cols:
            conn.execute(f"ALTER TABLE followups ADD COLUMN {name} {decl}")
    # `sends` was added after the first installs, so rows sent before that migrate
    # as sends=0 and the "already asked twice" / "event has passed" rules read them
    # as never sent. One send is the safe floor: it cannot trigger a close that
    # would not have happened, and it stops the same item being sent again as if
    # it were the first time.
    # One-shot repair for boards migrated by a version that only added the column:
    # rows already sent stayed at sends=0, so the "asked twice already" rules read
    # them as never sent. Guarded by a kv flag so it cannot keep rewriting rows.
    if conn.execute("SELECT 1 FROM kv WHERE k='sends_backfilled'").fetchone() is None:
        conn.execute(
            "UPDATE followups SET sends=1 WHERE sends=0 AND ("
            "(sent_at IS NOT NULL AND sent_at>0) OR "
            "(sent_msg_id IS NOT NULL AND sent_msg_id<>''))"
        )
        conn.execute("INSERT INTO kv(k,v) VALUES('sends_backfilled',?)", (str(_now()),))
        conn.commit()
    # --persist writes settings.json; this is the half that reads it back. A board
    # that was rebuilt (or migrated to another install) starts empty, and a silence
    # the owner asked to keep must survive that. No-op unless it is still in the
    # future and later than what the board holds.
    try:
        revived = silence.restore(conn, (load_settings() or {}).get("silence"), _now())
    except Exception:  # noqa: BLE001 - a broken settings file must not break the board
        revived = None
    if revived:
        conn.execute(
            "INSERT INTO log(run_at,kind,payload) VALUES(?,?,?)",
            (_now(), "silence", json.dumps(
                {"action": "restore", "source": revived["source"],
                 "reason": revived["reason"], "until": revived["until"],
                 "persist": True}, ensure_ascii=False)),
        )
    return conn


def _iso(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, local_tz()).isoformat(timespec="minutes")


def _parse(when: str) -> float:
    return _parse_spec(when)


def _get_wm(conn) -> float:
    r = conn.execute("SELECT last_ts FROM watermark WHERE surface='messages'").fetchone()
    return r["last_ts"] if r else _now() - 12 * 3600


def _set_wm(conn, ts: float) -> None:
    conn.execute(
        "INSERT INTO watermark(surface,last_ts) VALUES('messages',?) "
        "ON CONFLICT(surface) DO UPDATE SET last_ts=excluded.last_ts",
        (ts,),
    )


def _messages_since(since: float) -> tuple[list[dict], float | None]:
    """User and assistant turns after ``since`` in the owner's sessions, plus the
    raw timestamp of the last one returned (None if none) — the exact cursor the
    next apply should store."""
    state = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")) / "state.db"
    if not state.exists():
        return [], None
    types = chat_types()
    owners = owner_ids()
    c = sqlite3.connect(f"file:{state}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    rows = c.execute(
        f"""
        SELECT m.timestamp, m.role, m.content, s.source, s.chat_type, s.title
        FROM messages m JOIN sessions s ON s.id = m.session_id
        WHERE m.timestamp > ? AND m.role IN ('user','assistant')
          AND m.content IS NOT NULL AND length(trim(m.content)) > 0
          -- Sessions owned by the owner, DM only by default. A group session's
          -- 'user' turns can be other members: only read them with include_groups.
          AND s.chat_type IN ({','.join('?' * len(types))})
          AND s.user_id IN ({','.join('?' * len(owners))})
          AND m.content NOT LIKE '[Cron delivery:%'
        ORDER BY m.timestamp ASC
        """,
        (since, *types, *owners),
    ).fetchall()
    out = []
    last_ts = None
    for r in rows:
        text = (r["content"] or "").strip()
        if any(text.startswith(n) for n in NOISE):
            continue
        last_ts = r["timestamp"]
        out.append(
            {
                "t": _iso(r["timestamp"]),
                "role": r["role"],
                "src": f"{r['source']}/{r['chat_type'] or '-'}",
                "text": text[:MAX_MSG_CHARS],
            }
        )
    # A busy day (hundreds of turns) must not blow up the prompt: keep the tail,
    # which is where the live threads are.
    if len(out) > MAX_MESSAGES:
        out = out[-MAX_MESSAGES:]
    return out, last_ts


MUTE_WINDOW_S = 30 * 86400
MUTE_IGNORED_AFTER = 3


def muted_whys(conn, now: float | None = None) -> dict[str, str]:
    """Categories (``why``) the owner has pushed back on in the last 30 days.

    One ``annoyed`` or three ``ignored`` on sent followups mutes that category:
    its items stay in the table but no longer wake the agent into review.
    Lives here, not in wake.py: cron runs this file via runpy with no sys.path
    entry for scripts/, so it must never import its siblings.
    """
    now = _now() if now is None else now
    rows = conn.execute(
        "SELECT why, outcome, COUNT(*) AS n FROM followups "
        "WHERE sent_at IS NOT NULL AND sent_at>=? AND why IS NOT NULL "
        "AND outcome IN ('annoyed','ignored') GROUP BY why, outcome",
        (now - MUTE_WINDOW_S,),
    ).fetchall()
    muted: dict[str, str] = {}
    for r in rows:
        if r["outcome"] == "annoyed":
            muted[r["why"]] = "annoyed"
        elif r["n"] >= MUTE_IGNORED_AFTER:
            muted.setdefault(r["why"], f"ignored*{r['n']}")
    return muted


WHYS = ("care", "utility", "risk", "curiosity")


def _norm_why(v) -> str | None:
    """The category, lowercased, or None when it is not one of WHYS. Stored
    lowercase so the mute check (an exact match on why) cannot be dodged by case."""
    why = v.strip().lower() if isinstance(v, str) else ""
    return why if why in WHYS else None


def _norm_contract(v) -> str:
    """How often the item may be spoken, normalized. Empty/None means 'open'.

    A typo must not silently become a promise nobody keeps: an unknown value is an
    error at the caller (see `add` / `apply`), and 'open' is the only default, so
    every board written before this column existed keeps its old rules."""
    text = v.strip().lower() if isinstance(v, str) else ""
    return text or "open"


SEND_COOLDOWN_S = 90 * 60
SEND_MAX_IDS = 3
SEND_MAX_LINES = 6
SEND_TIMEOUT_S = 120
# How many times an item may be spoken at all, decided by `contract` and kept in
# code because a prompt cannot be enforced. `kind` stays a free-form label (health,
# paperwork, trip, ...) so the two never fight: one item is classified once and
# promised once, and a new label never needs a new rule.
#
#   ''/open   no promise: the revisit decides, the model closes it when it is over
#   notice    told once and never again: a code, a price, a forecast
#   reminder  said once and asked once: exercise, a form to hand in, a clinic visit
#
# why='care' keeps its own two-send cap from prompts/review.md §3 rule 0, which is
# about the category rather than the item. The union of both is what is enforced.
CONTRACTS = ("open", "notice", "reminder")
# Due = the revisit has come, nothing went out since it was set, and the item has
# not used up the sends its contract allows.
DUE_SQL = ("status='active' AND COALESCE(revisit_at,0)<=:ts "
           "AND (sent_at IS NULL OR sent_at < revisit_at) "
           "AND NOT ((COALESCE(NULLIF(contract,''),'open')='reminder' OR why='care') "
           "         AND sends>=2) "
           "AND NOT (COALESCE(NULLIF(contract,''),'open')='notice' AND sends>=1)")


def _get_kv(conn, k: str, default: float = 0.0) -> float:
    r = conn.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    try:
        return float(r["v"]) if r else default
    except (TypeError, ValueError):
        return default


def send_gate(conn, now: float | None = None) -> dict:
    """The one decision on whether a DM may go out now. digest, wake and send all
    call this; none of them re-derives night / silence / cooldown / mute on its own.

    held:     {id: "muted"|"night"|"silenced"|"cooling"} for due items that may not be sent
    sendable: due ids nothing holds back, ascending
    hold:     why nothing is sendable although something is due, else None

    A reminder or care row that has already been sent twice is not due at all, so
    it is held nowhere and never sendable: the cap sits in DUE_SQL, upstream of
    every gate here.
    """
    now = _now() if now is None else now
    night = _is_night(now)
    silenced = silence.effective(conn, now)
    cooling = (now - _get_kv(conn, "last_send", 0.0)) < SEND_COOLDOWN_S
    muted = muted_whys(conn, now)
    held: dict[int, str] = {}
    sendable: list[int] = []
    for r in conn.execute(f"SELECT id, why FROM followups WHERE {DUE_SQL} ORDER BY id",
                          {"ts": now}):
        reason = ("night" if night else "silenced" if silenced
                  else "muted" if r["why"] in muted
                  else "cooling" if cooling else None)
        if reason:
            held[r["id"]] = reason
        else:
            sendable.append(r["id"])
    hold = None
    if held and not sendable:
        reasons = set(held.values())
        # Same order as the refusal order in _send_refusal, so the line the
        # monitor prints and the reason `send` gives back cannot disagree.
        hold = next(x for x in ("night", "silenced", "cooling", "muted") if x in reasons)
    return {"now": now, "night": night, "cooling": cooling, "muted": muted,
            "silenced": bool(silenced), "silence": silenced,
            "silence_until": silenced["until"] if silenced else None,
            "silence_source": silenced["source"] if silenced else None,
            "held": held, "sendable": sendable, "may_send": bool(sendable),
            "hold": hold}


def cmd_digest(args) -> int:
    conn = connect()
    wm = since = _get_wm(conn)
    if args.hours:
        since = max(since, _now() - args.hours * 3600)
    msgs, last_ts = _messages_since(since)
    now = _now()
    gate = send_gate(conn, now)
    active = []
    for r in conn.execute("SELECT * FROM followups WHERE status='active' ORDER BY revisit_at").fetchall():
        due = r["id"] in gate["held"] or r["id"] in gate["sendable"]
        active.append({
            "id": r["id"], "key": r["key"], "kind": r["kind"], "why": r["why"],
            "contract": _norm_contract(r["contract"]),
            "subject": r["subject"], "quote": r["quote"], "hint": r["hint"],
            "revisit_at": _iso(r["revisit_at"]),
            "due": due,
            "held": r["id"] in gate["held"], "held_reason": gate["held"].get(r["id"]),
            "checks": r["checks"], "last_checked": _iso(r["last_checked"]),
            "status": r["status"],
            "sent_at": _iso(r["sent_at"]), "sent_msg_id": r["sent_msg_id"],
            "sends": r["sends"], "sent_text": (r["sent_text"] or "")[:MAX_SENT_TEXT_DIGEST],
            "outcome": r["outcome"],
        })
    payload = {
        "now": _iso(now),
        "watermark": _iso(since),
        # Raw float, not _iso(): minute rounding would drop or replay messages.
        # It is the last message *shown here*, so anything arriving between this
        # digest and the apply is still ahead of the cursor next run.
        "next_watermark": last_ts if last_ts is not None else wm,
        "new_messages": len(msgs),
        "messages": msgs,
        "followups": active,
        "due_count": sum(1 for f in active if f["due"]),
        "mode": "review" if gate["may_send"] else ("capture" if msgs else "quiet"),
        "may_send": gate["may_send"],
        "night": gate["night"],
        "cooling": gate["cooling"],
        "muted": gate["muted"],
        # Nothing may be sent until this time, whatever the items are worth: the
        # model still captures and updates, it just does not deliver anything.
        "silenced": ({"until": _iso(gate["silence_until"]),
                     "source": gate["silence_source"],
                     "reason": gate["silence"]["reason"]} if gate["silenced"] else None),
        "dev_log": dev_log(),
        "instructions": "See prompts/review.md: to DM the owner use followups.py send (it gates and "
                        "records the send), then write back with one followups.py apply "
                        "(watermark = next_watermark).",
    }
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def cmd_add(args) -> int:
    why = _norm_why(args.why)
    if why is None:
        print(json.dumps({"ok": False, "error": f"why must be {'|'.join(WHYS)}, got {args.why!r}"}))
        raise SystemExit(2)
    contract = _norm_contract(args.contract)
    if contract not in CONTRACTS:
        print(json.dumps({"ok": False, "error":
                          f"contract must be {'|'.join(CONTRACTS)}, got {args.contract!r}"}))
        raise SystemExit(2)
    conn = connect()
    cur = conn.execute(
        "INSERT INTO followups(key,kind,why,subject,quote,hint,revisit_at,created_at,contract) "
        "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
        "why=excluded.why,subject=excluded.subject,quote=excluded.quote,"
        "hint=excluded.hint,revisit_at=excluded.revisit_at,contract=excluded.contract "
        "RETURNING id",
        (args.key, args.kind, why, args.subject, args.quote, args.hint or "",
         _parse(args.revisit_at), _now(), contract),
    )
    print(json.dumps({"ok": True, "id": cur.fetchone()[0], "contract": contract}))
    return 0


def cmd_remind(args) -> int:
    """`add` for the two shapes an item can take, with the promise spelled out.

    A reminder job has to register itself without learning five flags, and the
    difference the owner cares about is "ask me once more" versus "just tell me":
    that is `--contract`. Everything else keeps add's defaults (why=care, +2h).

    `--told` means the job has already spoken: the cron reply, or the line the
    script printed, went out before this call. Only then is the first send
    recorded — a `notice` would otherwise still be due after being told once, and
    a `reminder` would get its two questions on top of the original message. It is
    opt-in because the other mistake is worse: counting a message nobody sent
    would spend a promise the owner never got to hear.
    """
    rc = cmd_add(argparse.Namespace(
        key=args.key, kind=args.kind or "reminder",
        why=args.why or "care", subject=args.subject,
        quote=args.quote or "", hint=args.hint or "",
        revisit_at=args.at or "+2h", contract=args.contract or "reminder"))
    if rc != 0 or not args.told:
        return rc
    conn = connect()
    now = _now()
    # CASE / COALESCE, not an assignment: re-registering the same key must not
    # reset how many times it has already been spoken, and a second call with
    # --told must not count the same message twice.
    conn.execute(
        "UPDATE followups SET "
        "sends=CASE WHEN sends=0 THEN 1 ELSE sends END, "
        "sent_at=COALESCE(sent_at, ?), "
        "sent_text=CASE WHEN sent_text='' THEN ? ELSE sent_text END, "
        "checks=checks+1 "
        "WHERE key=?",
        (now, (args.text or args.subject)[:MAX_SENT_TEXT], args.key),
    )
    return 0


def cmd_list(args) -> int:
    conn = connect()
    q = "SELECT * FROM followups"
    if not args.all:
        q += " WHERE status='active'"
    q += " ORDER BY revisit_at"
    rows = conn.execute(q).fetchall()
    for r in rows:
        contract = _norm_contract(r["contract"])
        promise = "" if contract == "open" else f" contract={contract}"
        print(f"#{r['id']:<3} [{r['status']:<6}] {_iso(r['revisit_at'])[:16]:<16} "
              f"{r['why']:<9} {r['subject']}  ({r['kind']}{promise}) "
              f"checks={r['checks']} sends={r['sends']}")
    if not rows:
        print("(none)")
    return 0


def cmd_due(args) -> int:
    conn = connect()
    ts = _parse(args.at) if args.at else _now()
    # DUE_SQL, not a second copy of it: the gate and this command must agree on
    # what is due, so the cap on reminder / care applies here too and the two
    # cannot drift apart. Named placeholder because DUE_SQL names its own ?.
    rows = conn.execute(
        f"SELECT * FROM followups WHERE {DUE_SQL} ORDER BY revisit_at",
        {"ts": ts},
    ).fetchall()
    print(json.dumps([dict(r) | {"revisit_at": _iso(r["revisit_at"])} for r in rows], ensure_ascii=False))
    return 0


def cmd_checked(args) -> int:
    """Mark as looked-at. Always moves revisit_at forward: a checked item that stays
    due would wake the gate every 15 minutes forever."""
    conn = connect()
    r = conn.execute("SELECT checks, revisit_at FROM followups WHERE id=?", (args.id,)).fetchone()
    if r is None:
        print(json.dumps({"ok": False, "error": f"no followup {args.id}"}))
        raise SystemExit(2)
    backoff = min(86400 * (2 ** min(r["checks"], 3)), 7 * 86400)
    nxt = _parse(args.snooze) if args.snooze else _now() + backoff
    conn.execute(
        "UPDATE followups SET checks=checks+1, last_checked=?, revisit_at=? WHERE id=?",
        (_now(), nxt, args.id),
    )
    print(json.dumps({"ok": True, "id": args.id, "next": _iso(nxt)}))
    return 0


def _set_kv(conn, k: str, v: float) -> None:
    conn.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                 (k, str(v)))


def cmd_setup(args) -> int:
    """Write this install's owner id / DM target. Nothing identifying ships in the repo."""
    cur = load_settings()
    if args.owner_id:
        cur["owner_id"] = str(args.owner_id)
    if args.dm_target:
        cur["dm_target"] = str(args.dm_target)
    if args.timezone:
        cur["timezone"] = str(args.timezone)
    if args.include_groups is not None:
        cur["include_groups"] = args.include_groups
    if args.dev_log is not None:
        cur["dev_log"] = args.dev_log
    if args.silence_tool is not None:
        cur["silence_tool"] = args.silence_tool
    if args.shadow is not None:
        cur["shadow"] = args.shadow
    cur.setdefault("include_groups", False)
    cur.setdefault("dev_log", False)
    # silence_tool keeps whatever was stored: an owner's explicit --no-silence-tool
    # must survive a later setup that does not mention it.
    cur.setdefault("silence_tool", True)
    # Same for shadow: turning the delivery off is the owner's call, and a setup
    # that does not pass --shadow/--no-shadow must never silently switch it back on.
    cur.setdefault("shadow", False)
    settings_path().write_text(json.dumps(cur, indent=2), encoding="utf-8")
    saved = settings_path()
    os.chmod(saved, 0o600)
    connect().close()  # create the DB + schema so digest/wake work right after setup
    print(json.dumps({"ok": True, "path": str(saved), "settings": cur}, ensure_ascii=False))
    # Read-only health check. stderr keeps stdout a single JSON document; a WARN
    # here is advice, never a setup failure.
    try:
        bad = [c for c in _doctor(fix=False)["checks"] if c["status"] != "OK"]
    except Exception as e:  # noqa: BLE001
        bad = [{"status": "WARN", "name": "doctor", "detail": f"{type(e).__name__}: {e}"}]
    if bad:
        print("doctor:", file=sys.stderr)
        for c in bad[:5]:
            print(f"  [{c['status']}] {c['name']}: {c['detail']}", file=sys.stderr)
        print("  details: followups.py doctor   (fix the cron job: followups.py doctor --fix)",
              file=sys.stderr)
    return 0


def cmd_dm_target(_args) -> int:
    print(dm_target())
    return 0


def cmd_mark(args) -> int:
    """Advance the wake gate: 'capture' after extraction, 'sent' after a message."""
    conn = connect()
    now = _now()
    keys = []
    if args.capture:
        _set_kv(conn, "last_capture", now)
        _set_wm(conn, now)          # one cursor, not two
        keys.append("last_capture")
    if args.sent:
        _set_kv(conn, "last_send", now)
        keys.append("last_send")
    if not keys:
        raise SystemExit("mark needs --capture and/or --sent")
    print(json.dumps({"ok": True, "marked": keys}))
    return 0


def cmd_sent(args) -> int:
    """Record a delivered message: the only receipt that survives `hermes send`.

    A send with no message_id is a failure, not a success — recording it anyway
    would mark an undelivered followup as done and start the cooldown for nothing.
    """
    if not (args.msg_id or "").strip():
        print(json.dumps({"ok": False, "error": "msg-id required: the send failed, do not mark it sent"}))
        raise SystemExit(2)
    conn = connect()
    now = _now()
    cur = conn.execute(
        "UPDATE followups SET sent_at=?, sent_msg_id=?, checks=checks+1, "
        "sends=sends+1, sent_text=?, revisit_at=? WHERE id=?",
        (now, args.msg_id.strip(), (args.text or "")[:MAX_SENT_TEXT], now + 86400, args.id),
    )
    if cur.rowcount == 0:
        print(json.dumps({"ok": False, "error": f"no followup {args.id}"}))
        raise SystemExit(2)
    _set_kv(conn, "last_send", now)
    print(json.dumps({"ok": True, "id": args.id, "msg_id": args.msg_id or ""}))
    return 0


def _send_refusal(conn, ids: list[int], text: str) -> tuple[str, str] | None:
    """(reason, detail) when this DM must not go out; None when it may."""
    gate = send_gate(conn)
    if gate["night"]:
        return "night", "no DMs between 23:00 and 08:00"
    if gate["cooling"]:
        return "cooling", f"a DM went out less than {SEND_COOLDOWN_S // 60} minutes ago"
    if gate["silence_until"]:
        # After cooling on purpose: the cooldown is a fact about the last message,
        # the silence is an intent about all of them, and send_gate already gives
        # that intent priority over everything except night.
        st = gate["silence"] or {}
        return "silenced", (f"silenced until {_iso(gate['silence_until'])} "
                            f"({gate['silence_source'] or 'unknown'}"
                            + (f": {st['reason']}" if st.get("reason") else "") + ")")
    rows = {r["id"]: r for r in conn.execute(
        f"SELECT id, why, status FROM followups WHERE id IN ({','.join('?' * len(ids))})", ids)}
    hit = sorted(i for i in ids if i in rows and rows[i]["why"] in gate["muted"])
    if hit:
        return "muted", f"ids {hit}: category muted by the owner's feedback"
    for i in ids:
        if i not in rows:
            return "not_found", f"no followup {i}"
        if rows[i]["status"] != "active":
            return "not_active", f"followup {i} is {rows[i]['status']}"
        if i not in gate["sendable"]:
            return "not_due", f"followup {i} is not due (or was already sent)"
    if len(ids) > SEND_MAX_IDS:
        return "too_many_ids", f"{len(ids)} ids; at most {SEND_MAX_IDS} per DM"
    if not text:
        return "empty_text", "the message body is empty"
    lines = [l for l in text.splitlines() if l.strip()]
    if len(lines) > SEND_MAX_LINES:
        return "too_many_lines", f"{len(lines)} lines; at most {SEND_MAX_LINES} (shorten it, nothing is cut)"
    return None


def _send_result(rc: int, out: str, err: str) -> tuple[str | None, str]:
    """(message_id, "") on a real delivery, else (None, why). `hermes send --json`
    exits 0 on success *and* on a skipped send; only a message_id proves delivery."""
    doc = None
    start = out.find("{")
    if start >= 0:
        try:
            doc, _ = json.JSONDecoder().raw_decode(out[start:])
        except ValueError:
            doc = None
    if not isinstance(doc, dict):
        return None, f"hermes send exited {rc} without a JSON result: {_last_line(err, out)}"
    if doc.get("error") or doc.get("success") is not True:
        return None, f"hermes send failed: {doc.get('error') or 'success is not true'}"
    if doc.get("skipped"):
        return None, f"hermes send skipped it: {doc.get('reason') or doc.get('note') or 'no reason'}"
    mid = str(doc.get("message_id") if doc.get("message_id") is not None else "").strip()
    if not mid or mid in ("None", "null"):
        return None, "hermes send reported success but no message_id"
    if rc != 0:
        return None, f"hermes send exited {rc}"
    return mid, ""


def cmd_send(args) -> int:
    """Gate, deliver and record one DM. The receipt is committed right after the
    send, in its own transaction, so it never waits on (or rolls back with) apply.
    Re-running it for the same ids is refused: they are no longer due."""
    def done(rc: int, **out) -> int:
        print(json.dumps(out, ensure_ascii=False))
        return rc

    try:
        ids = [int(x) for x in args.ids.split(",") if x.strip()]
    except ValueError:
        return done(2, ok=False, refused="bad_ids", detail=f"--ids must be like 12,15: {args.ids!r}")
    if not ids or len(set(ids)) != len(ids):
        return done(2, ok=False, refused="bad_ids", detail="--ids must list distinct ids")
    try:
        if args.text_file and args.text_file != "-":
            text = Path(args.text_file).read_text(encoding="utf-8")
        else:
            text = "" if sys.stdin.isatty() else sys.stdin.read()
    except OSError as e:
        return done(2, ok=False, refused="empty_text", detail=f"cannot read the body: {e}")
    text = text.strip()
    try:
        target = dm_target()
    except SystemExit as e:
        return done(2, ok=False, refused="not_configured", detail=str(e))

    conn = connect()
    # One send at a time: a second caller waits, then sees the ids no longer due.
    lock = open(db_path().parent / "send.lock", "w")
    try:
        try:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        except ImportError:  # no flock (Windows): the not-due check still applies
            pass
        refusal = _send_refusal(conn, ids, text)
        if refusal:
            return done(2, ok=False, refused=refusal[0], detail=refusal[1])

        # --- delivery seam (silence / shadow) ---
        # Everything that decides *whether* a message goes out belongs above this
        # line; everything that decides *how* it goes out (delivery, shadow outbox)
        # belongs below it.

        if shadow_on():
            # Shadow: the decision is real, the delivery is not. Nothing reaches
            # Hermes, but the cooldown still starts, so the board keeps the rhythm
            # a real run would have had. The followups rows stay untouched — no
            # sends, no sent_at — because a line in outbox/ is not a message that
            # went out, and the next review must still be free to send it for real.
            now = _now()
            p = record_shadow(ids, text, target, now)
            _set_kv(conn, "last_send", now)
            return done(0, ok=True, shadow=True, recorded=False,
                       would_send={"ids": ids, "text": text, "target": target},
                       outbox=str(p))

        rc, out, err = _hermes("send", "--to", target, "--json", "--file", "-",
                               timeout=SEND_TIMEOUT_S, stdin=text)
        if rc == 124:
            # It may well have gone out; only the message_id is missing. Start the
            # cooldown so the next run does not send it again at once, but leave the
            # items unsent: nothing proves delivery.
            _set_kv(conn, "last_send", _now())
            return done(3, ok=False, refused="timeout", note="message may have been delivered",
                        ids=ids)
        mid, why = _send_result(rc, out, err)
        if mid is None:
            return done(3, ok=False, error=why, ids=ids)

        now = _now()
        try:
            conn.execute("BEGIN IMMEDIATE")
            for fid in ids:
                conn.execute("UPDATE followups SET sent_at=?, sent_msg_id=?, checks=checks+1, "
                             "sends=sends+1, sent_text=?, revisit_at=? WHERE id=?",
                             (now, mid, text[:MAX_SENT_TEXT], now + 86400, fid))
            _set_kv(conn, "last_send", now)
            conn.execute("COMMIT")
        except Exception as e:  # noqa: BLE001 - delivered but unrecorded: say so loudly
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            return done(4, ok=False, error=f"sent but NOT recorded: {type(e).__name__}: {e}",
                        msg_id=mid, ids=ids, text=text)
        return done(0, ok=True, msg_id=mid, ids=ids, sent=len(ids))
    finally:
        lock.close()


# --- shadow mode: the same decision path, a different delivery ---
# Shadow mode runs everything a real run runs — capture, review, the send gates —
# but never hands a message to Hermes. What would have gone out is appended to
# outbox/YYYY-MM-DD.jsonl instead, so the owner can read "what it would have said"
# in the middle of a real week without a single ping landing. The files live next
# to followups.db: same owner-only permissions, same HERMES_HOME, nothing to install.


def outbox_dir() -> Path:
    """<HERMES_HOME>/plugin-data/hermes-autonomous/outbox, mode 0700.

    Created on demand; it is only a directory the plugin itself ever reads or
    writes, so nothing here should be treated as a public inbox."""
    d = db_path().parent / "outbox"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:  # pragma: no cover - non-POSIX filesystem
        pass
    return d


def outbox_path(now: float | None = None) -> Path:
    """Today's outbox file (local date, so the owner reads one day at a time).

    Only the path: recording is what creates it. Split off from record_shadow() so
    a caller can point at the file it would write before anything is decided."""
    ts = _now() if now is None else now
    return outbox_dir() / f"{datetime.fromtimestamp(ts, local_tz()).strftime('%Y-%m-%d')}.jsonl"


def record_shadow(ids: list[int], text: str, target: str, now: float | None = None) -> Path:
    """Append one would-be message to the day's outbox; returns that file.

    One append, one close — shadow mode adds nothing the owner has to delete, and
    the line is the exact thing a real send would have delivered."""
    ts = _now() if now is None else now
    p = outbox_path(ts)
    line = {"at": datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds"),
            "ids": list(ids), "text": text, "target": target, "reason": "shadow"}
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")
    try:
        os.chmod(p, 0o600)
    except OSError:  # pragma: no cover - non-POSIX filesystem
        pass
    return p


def cmd_outcome(args) -> int:
    conn = connect()
    if args.value not in ("accepted", "ignored", "annoyed", "useless", "unknown"):
        raise SystemExit("outcome must be accepted|ignored|annoyed|useless|unknown")
    cur = conn.execute("UPDATE followups SET outcome=? WHERE id=?", (args.value, args.id))
    if cur.rowcount == 0:
        print(json.dumps({"ok": False, "error": f"no followup {args.id}"}))
        raise SystemExit(2)
    print(json.dumps({"ok": True, "id": args.id, "outcome": args.value}))
    return 0


def cmd_close(args) -> int:
    conn = connect()
    cur = conn.execute(
        "UPDATE followups SET status='closed', note=COALESCE(?,note) WHERE id=?", (args.note, args.id)
    )
    if cur.rowcount == 0:
        print(json.dumps({"ok": False, "error": f"no followup {args.id}"}))
        raise SystemExit(2)
    print(json.dumps({"ok": True}))
    return 0


def cmd_silence(args) -> int:
    """Set, extend or lift the silence. JSON only: this call must never reach the owner.

    A bare call extends (or starts) the silence for the default duration instead of
    cancelling it — an argumentless invocation is far more likely to be "stay quiet
    for now" than "speak again", and lifting a seal is what --clear is for.
    --clear only lifts the source it was told to, so a model can never erase the
    owner's silence; --owner-resume is the owner's chat command lifting everything.
    """
    conn = connect()
    now = _now()
    if args.owner_resume:
        action = "clear"
        state = None
        for key in (silence.MODEL_KEY, silence.OWNER_KEY):
            silence.store(conn, key, None, now)
        settings = load_settings()
        if "silence" in settings:
            del settings["silence"]
            p = settings_path()
            p.write_text(json.dumps(settings, indent=2), encoding="utf-8")
            os.chmod(p, 0o600)
        src = "owner"
    else:
        src = args.source
        key = silence.OWNER_KEY if src == "owner" else silence.MODEL_KEY
        cur = silence.effective(conn, now)
        if args.clear:
            state = None
            action = "clear"
        else:
            try:
                until = silence.parse_spec(now, for_s=args.f, until_iso=args.until)
            except ValueError as e:
                print(json.dumps({"ok": False, "error": str(e)}))
                return 2
            action = "set" if cur is None or until <= cur["until"] else "extend"
            state = {"until": until, "reason": (args.reason or "").strip(), "at": now}
            if args.persist:
                settings = load_settings()
                settings["silence"] = {"until": state["until"], "reason": state["reason"],
                                        "at": state["at"], "source": src}
                p = settings_path()
                p.write_text(json.dumps(settings, indent=2), encoding="utf-8")
                os.chmod(p, 0o600)
        silence.store(conn, key, state, now)
    # Append-only audit: after the fact the board must answer "why was it quiet then".
    conn.execute(
        "INSERT INTO log(run_at,kind,payload) VALUES(?,?,?)",
        (now, "silence", json.dumps(
            {"action": action, "source": src,
             "reason": (state["reason"] if state else "") or (args.reason or ""),
             "until": state["until"] if state else None, "persist": bool(args.persist)},
            ensure_ascii=False)),
    )
    live = silence.effective(conn, now)
    print(json.dumps({"ok": True, "action": action,
                      "until": _iso(live["until"]) if live else None,
                      "source": live["source"] if live else None}, ensure_ascii=False))
    return 0


def cmd_shadow(_args) -> int:
    """Report the switch as it is read right now (settings or the env override).

    Read-only and deliberately tiny: it is what the review agent and the owner ask
    for, and it must not turn a probe into a decision."""
    print(json.dumps({"on": shadow_on()}))
    return 0


class ApplyError(Exception):
    """A bad apply document. Raised inside the transaction, so it rolls back."""


APPLY_KEYS = ("new_followups", "decisions", "sent", "watermark", "outcomes", "close")
FOLLOWUP_FIELDS = ("key", "why", "subject", "quote", "revisit_at", "hint", "kind",
                   "contract")
FOLLOWUP_REQUIRED = ("key", "why", "subject", "kind", "revisit_at")  # same as `add`
ACTIONS = ("silent", "act_report", "ask")
OUTCOMES = ("accepted", "ignored", "annoyed", "useless", "unknown")


def _list(doc: dict, name: str) -> list:
    v = doc.get(name)
    if v is None:
        return []
    if not isinstance(v, list):
        raise ApplyError(f"{name}: must be a list")
    return v


def _obj(v, where: str, allowed: tuple) -> dict:
    if not isinstance(v, dict):
        raise ApplyError(f"{where}: must be an object")
    extra = sorted(set(v) - set(allowed))
    if extra:
        raise ApplyError(f"{where}: unknown field(s) {extra}")
    return v


def _id(conn, v, where: str) -> int:
    if not isinstance(v, int) or isinstance(v, bool):
        raise ApplyError(f"{where}: id must be an integer, got {v!r}")
    if conn.execute("SELECT 1 FROM followups WHERE id=?", (v,)).fetchone() is None:
        raise ApplyError(f"{where}: no followup {v}")
    return v


def _when(v, where: str) -> float:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if not isinstance(v, str) or not v.strip():
        raise ApplyError(f"{where}: required (ISO time, 'now', '+12h', '+2d')")
    try:
        return _parse(v.strip())
    except (ValueError, SystemExit):
        raise ApplyError(f"{where}: bad time {v!r}") from None


def _apply(conn, doc: dict) -> dict:
    """Every write of one review run. Caller owns BEGIN/COMMIT/ROLLBACK."""
    now = _now()
    res: dict = {"added": [], "outcomes": [], "closed": [], "checked": [], "sent": []}

    for i, f in enumerate(_list(doc, "new_followups")):
        where = f"new_followups[{i}]"
        _obj(f, where, FOLLOWUP_FIELDS)
        for k in FOLLOWUP_REQUIRED:
            if k == "revisit_at":
                continue
            if not isinstance(f.get(k), str) or not f[k].strip():
                raise ApplyError(f"{where}: missing {k}")
        why = _norm_why(f["why"])
        if why is None:
            raise ApplyError(f"{where}: why must be {'|'.join(WHYS)}, got {f['why']!r}")
        contract = _norm_contract(f.get("contract"))
        if contract not in CONTRACTS:
            raise ApplyError(f"{where}: contract must be {'|'.join(CONTRACTS)}, "
                             f"got {f.get('contract')!r}")
        revisit = _when(f.get("revisit_at"), f"{where}.revisit_at")
        if revisit < now:
            raise ApplyError(f"{where}.revisit_at: {f.get('revisit_at')!r} is in the past")
        # Same upsert as `add`: sent_at / checks / outcome / status survive.
        row = conn.execute(
            "INSERT INTO followups(key,kind,why,subject,quote,hint,revisit_at,created_at,contract) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
            "why=excluded.why,subject=excluded.subject,quote=excluded.quote,"
            "hint=excluded.hint,revisit_at=excluded.revisit_at,contract=excluded.contract "
            "RETURNING id",
            (f["key"].strip(), f["kind"], why, f["subject"], f.get("quote") or "",
             f.get("hint") or "", revisit, now, contract),
        ).fetchone()
        res["added"].append(row[0])

    # The receipt is validated before outcomes/close run, so "active" means active
    # before this run, not after a close earlier in the same document.
    sent = doc.get("sent")
    sent_ids: list[int] = []
    if sent is not None:
        _obj(sent, "sent", ("id", "ids", "msg_id", "text"))
        if ("id" in sent) == ("ids" in sent):
            raise ApplyError("sent: give exactly one of id / ids")
        raw_ids = sent["ids"] if "ids" in sent else [sent["id"]]
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ApplyError("sent.ids: must be a non-empty list")
        sent_ids = list(dict.fromkeys(_id(conn, v, "sent") for v in raw_ids))
        if len(sent_ids) > SEND_MAX_IDS:
            raise ApplyError(f"sent.ids: {len(sent_ids)} ids; at most {SEND_MAX_IDS} per message")
        for fid in sent_ids:
            st = conn.execute("SELECT status FROM followups WHERE id=?", (fid,)).fetchone()[0]
            if st != "active":
                raise ApplyError(f"sent: followup {fid} is {st}, not active")
        # A send with no message_id is a failure: never record it as delivered.
        msg_id = str(sent.get("msg_id") or "").strip()
        if not msg_id:
            raise ApplyError("sent.msg_id: required — the send failed, do not mark it sent")
        sent_text = sent.get("text")
        if sent_text is None:
            sent_text = ""
        if not isinstance(sent_text, str):
            raise ApplyError("sent.text: must be a string (the message as sent)")
        lines = [l for l in sent_text.splitlines() if l.strip()]
        if len(lines) > SEND_MAX_LINES:
            raise ApplyError(f"sent.text: {len(lines)} lines; at most {SEND_MAX_LINES}")
        sent_text = sent_text[:MAX_SENT_TEXT]

    for i, o in enumerate(_list(doc, "outcomes")):
        where = f"outcomes[{i}]"
        _obj(o, where, ("id", "value", "close", "note"))
        fid = _id(conn, o.get("id"), where)
        if o.get("value") not in OUTCOMES:
            raise ApplyError(f"{where}: value must be {'|'.join(OUTCOMES)}")
        conn.execute("UPDATE followups SET outcome=? WHERE id=?", (o["value"], fid))
        res["outcomes"].append(fid)
        if o.get("close"):
            conn.execute("UPDATE followups SET status='closed', note=COALESCE(?,note) WHERE id=?",
                         (o.get("note"), fid))
            res["closed"].append(fid)

    for i, c in enumerate(_list(doc, "close")):
        where = f"close[{i}]"
        _obj(c, where, ("id", "note"))
        fid = _id(conn, c.get("id"), where)
        conn.execute("UPDATE followups SET status='closed', note=COALESCE(?,note) WHERE id=?",
                     (c.get("note"), fid))
        res["closed"].append(fid)

    seen: set[int] = set()
    for i, d in enumerate(_list(doc, "decisions")):
        where = f"decisions[{i}]"
        _obj(d, where, ("id", "action", "reason", "snooze", "score"))
        # score is the decider's rubric: not interpreted, only kept in the log payload.
        if "score" in d and not isinstance(d["score"], dict):
            raise ApplyError(f"{where}: score must be an object")
        fid = _id(conn, d.get("id"), where)
        if fid in seen:
            raise ApplyError(f"{where}: duplicate decision for followup {fid}")
        seen.add(fid)
        action = d.get("action")
        if action not in ACTIONS:
            raise ApplyError(f"{where}: action must be {'|'.join(ACTIONS)}, got {action!r}")
        if d.get("snooze") is not None and action != "silent":
            raise ApplyError(f"{where}: snooze only applies to action=silent")
        if action != "silent":
            # act_report / ask means a message went out: `send` recorded it, or this
            # document carries the receipt. Otherwise it is a claim with no proof.
            prev = conn.execute("SELECT sent_msg_id FROM followups WHERE id=?", (fid,)).fetchone()[0]
            if not (prev or "").strip() and fid not in sent_ids:
                raise ApplyError(f"{where}: act_report/ask without a send receipt "
                                 f"(followup {fid} was never sent)")
            continue  # the send receipt or a later outcome settles it
        if fid in sent_ids:
            raise ApplyError(f"{where}: followup {fid} is marked silent but also sent")
        # Same as `checked`: always move revisit_at forward, or it stays due forever.
        checks = conn.execute("SELECT checks FROM followups WHERE id=?", (fid,)).fetchone()[0]
        backoff = min(86400 * (2 ** min(checks or 0, 3)), 7 * 86400)
        if d.get("snooze") is not None:
            nxt = _when(d["snooze"], f"{where}.snooze")
            if nxt <= now:
                raise ApplyError(f"{where}.snooze: {d['snooze']!r} is not in the future")
        else:
            nxt = now + backoff
        conn.execute("UPDATE followups SET checks=checks+1, last_checked=?, revisit_at=? WHERE id=?",
                     (now, nxt, fid))
        res["checked"].append({"id": fid, "next": _iso(nxt)})

    booked = False
    for fid in sent_ids:
        # `followups.py send` already booked this message: a receipt passed back
        # again (old prompts do) must not count it twice or restart the cooldown.
        prev = conn.execute("SELECT sent_msg_id FROM followups WHERE id=?", (fid,)).fetchone()[0]
        if prev == msg_id:
            res.setdefault("already_recorded", []).append(fid)
            continue
        conn.execute("UPDATE followups SET sent_at=?, sent_msg_id=?, checks=checks+1, "
                     "sends=sends+1, sent_text=?, revisit_at=? WHERE id=?",
                     (now, msg_id, sent_text, now + 86400, fid))
        res["sent"].append(fid)
        booked = True
    if booked:
        _set_kv(conn, "last_send", now)

    wm = doc.get("watermark")
    if not isinstance(wm, (int, float)) or isinstance(wm, bool) or not wm > 0:
        raise ApplyError("watermark: required, the raw next_watermark float from digest")
    if wm > now + 60:
        raise ApplyError(f"watermark: {wm} is in the future; it would skip messages")
    cur_wm = conn.execute("SELECT last_ts FROM watermark WHERE surface='messages'").fetchone()
    if cur_wm is not None and wm < cur_wm[0]:
        raise ApplyError(f"watermark would move backwards: {wm} < current {cur_wm[0]}; "
                         "it would replay messages")
    _set_wm(conn, float(wm))
    _set_kv(conn, "last_capture", now)
    res["watermark"] = float(wm)

    res["log_id"] = conn.execute(
        "INSERT INTO log(run_at,kind,payload) VALUES(?,?,?)",
        (now, "apply", json.dumps(doc, ensure_ascii=False)),
    ).lastrowid
    return res


def cmd_apply(args) -> int:
    """Write back one whole review run — followups, decisions, send receipt,
    watermark, log — in a single transaction. All or nothing."""
    def fail(msg: str) -> int:
        print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False))
        return 2

    try:
        if args.file and args.file != "-":
            raw = Path(args.file).read_text(encoding="utf-8")
        else:
            if sys.stdin.isatty():
                return fail("apply: pass the JSON on stdin or with --file")
            raw = sys.stdin.read()
        doc = json.loads(raw)
    except (OSError, ValueError) as e:
        return fail(f"apply: cannot read JSON: {e}")
    if not isinstance(doc, dict):
        return fail("apply: top level must be a JSON object")
    extra = sorted(set(doc) - set(APPLY_KEYS))
    if extra:
        return fail(f"apply: unknown field(s) {extra}")

    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        res = _apply(conn, doc)
        conn.execute("COMMIT")
    except Exception as e:  # noqa: BLE001 - any failure must roll everything back
        if conn.in_transaction:  # some errors (disk full, ...) already rolled back
            conn.execute("ROLLBACK")
        msg = str(e) if isinstance(e, ApplyError) else f"{type(e).__name__}: {e}"
        return fail(f"apply rolled back, nothing written: {msg}")
    print(json.dumps({"ok": True, **res}, ensure_ascii=False))
    return 0


def cmd_watermark(args) -> int:
    conn = connect()
    if args.set:
        _set_wm(conn, _parse(args.set))
        print(json.dumps({"ok": True, "watermark": args.set}))
    else:
        print(json.dumps({"watermark": _iso(_get_wm(conn))}))
    return 0


def _recent_runs(conn, n: int) -> list[tuple[float, str, dict]]:
    """Newest-first (run_at, kind, doc). A payload that is not a JSON object reads as {}."""
    out = []
    for r in conn.execute("SELECT run_at, kind, payload FROM log ORDER BY id DESC LIMIT ?", (n,)):
        try:
            doc = json.loads(r["payload"] or "")
        except ValueError:
            doc = None
        out.append((r["run_at"], r["kind"] or "apply",
                   doc if isinstance(doc, dict) else {}))
    return out


def _sent_ids(doc: dict) -> list:
    s = doc.get("sent")
    if not isinstance(s, dict):
        return []
    ids = s.get("ids") if "ids" in s else [s.get("id")]
    return ids if isinstance(ids, list) else []


def cmd_why(_args) -> int:
    conn = connect()
    muted = muted_whys(conn)
    print(f"Muted categories (last 30 days: muted after 1 annoyed / {MUTE_IGNORED_AFTER} ignored):")
    for why, reason in sorted(muted.items()):
        print(f"  {why}: {reason}")
    if not muted:
        print("  (none)")
    runs = _recent_runs(conn, 5)
    print("Decisions from the last 5 reviews:")
    for run_at, _kind, doc in runs:
        decisions = [d for d in doc.get("decisions") or [] if isinstance(d, dict)]
        if not decisions:
            print(f"  {_iso(run_at)[:16]}  (no decisions)")
        for d in decisions:
            reason = str(d.get("reason") or "").replace("\n", " ")[:80]
            print(f"  {_iso(run_at)[:16]}  #{d.get('id')} {d.get('action')}  {reason}".rstrip())
    if not runs:
        print("  (no reviews yet)")
    return 0


def _first_line(text: str, limit: int = 80) -> str:
    """The first non-blank line of a message, flattened to one line.

    A message can be several lines; the timeline is one line per event, so the
    rest is dropped rather than breaking the read."""
    for line in (text or "").splitlines():
        line = " ".join(line.split())
        if line:
            return line[:limit]
    return ""


def _outbox_entries(floor: float) -> list[tuple[float, list, str]]:
    """Newest-first (ts, ids, text) over every outbox file at or after ``floor``.

    The outbox is the only record of a shadowed send — nothing else knows it
    happened — so it is read here rather than from the log table. A missing
    directory is not an error: it just means nothing was shadowed yet."""
    d = outbox_dir()
    if not d.is_dir():
        return []
    out: list[tuple[float, list, str]] = []
    for p in sorted(d.glob("*.jsonl")):
        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except OSError:  # pragma: no cover - a vanished file is nothing
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:  # pragma: no cover - a torn line is nothing
                continue
            if not isinstance(row, dict):
                continue
            try:
                ts = datetime.fromisoformat(row["at"]).timestamp()
            except (KeyError, TypeError, ValueError):
                continue
            if ts < floor:
                continue
            out.append((ts, row.get("ids") or [], row.get("text") or ""))
    return sorted(out, key=lambda r: r[0], reverse=True)


def _timeline_entry(doc: dict) -> tuple[str, str] | None:
    """One read-aloud line out of an apply doc: the first decision, id and all.

    A run makes several decisions; reading every one would bury the ones that
    mattered, so the first is the one a review would have spoken about."""
    for d in doc.get("decisions") or []:
        if isinstance(d, dict) and d.get("id") is not None and d.get("action"):
            detail = f"#{d.get('id')} {d.get('action')}"
            reason = _first_line(d.get("reason"))
            if reason:
                detail = f"{detail} — {reason}"
            return ("decided", detail)
    return None


def _timeline(days: int = 7, now: float | None = None) -> list[tuple[float, str, str]]:
    """Newest-first, one line per event: shadow sends and decisions, merged.

    The outbox and the log table record different things — a shadowed send
    touches only the outbox, a decision only the log — so the two are read apart
    and merged here, each filtered by its own clock (`at` in the outbox,
    `run_at` in the log). ``now`` lets a fake clock read history the same way."""
    floor = (_now() if now is None else now) - days * 86400
    rows: list[tuple[float, str, str]] = []
    for ts, ids, text in _outbox_entries(floor):
        detail = f"ids {','.join(str(i) for i in ids)}"
        body = _first_line(text)
        if body:
            detail = f"{detail} · {body}"
        rows.append((ts, "shadow", detail))
    for run_at, _kind, doc in _recent_runs(connect(), 500):
        if run_at < floor:
            continue
        entry = _timeline_entry(doc)
        if entry:
            rows.append((run_at, *entry))
    return sorted(rows, key=lambda r: r[0], reverse=True)


def _print_review(run_at: float, kind: str, doc: dict) -> None:
    """One review line, silence records included (the audit half of the board)."""
    if kind == "silence":
        # "Why was it quiet then?" is answered here, next to the reviews.
        until = _iso(doc.get("until")) if doc.get("until") else "-"
        action = doc.get("action") or "?"
        src = doc.get("source") or "?"
        print(f"{_iso(run_at)[:16]}  silence {action:<7}  until={until[:16]}  {src}"
              + (f"  {str(doc['reason'])[:40]}" if doc.get("reason") else ""))
        return
    decisions = doc.get("decisions") or []
    sent = _sent_ids(doc)
    # The apply doc carries no mode; a run that decided or sent something was a review.
    mode = "review" if decisions or sent else "capture"
    print(f"{_iso(run_at)[:16]}  mode={mode:<7}  sent={len(sent)}  decisions={len(decisions)}")


def cmd_log(args) -> int:
    """Last 10 reviews one per line; with --timeline, the outbox and the log
    merged newest-first, so the owner reads one pass instead of two."""
    if getattr(args, "timeline", False):
        for ts, tag, detail in _timeline(getattr(args, "days", 7)):
            when = _iso(ts)[:16].replace("T", " ")
            print(f"{when} [{tag}] {detail}".rstrip())
        return 0
    conn = connect()
    runs = _recent_runs(conn, 10)
    for run_at, kind, doc in runs:
        _print_review(run_at, kind, doc)
    if not runs:
        print("(no reviews yet)")
    return 0


# -- doctor ------------------------------------------------------------------
# Upgrades have no post-update hook, so old installs keep whatever cron job the
# README of the day told them to create. doctor finds that job and, with --fix,
# edits it in place. It never creates, removes or recreates a job.

PLUGIN_DIR = Path(__file__).resolve().parent.parent
WAKE_SCRIPT = "followup-wake.py"
DIGEST_SCRIPT = "followup-digest.py"
JOB_NAMES = ("proactive follow-ups", "主动跟进")
FIX_ARGS = ("--monitor-script", WAKE_SCRIPT, "--deliver", "local", "--failure-deliver", "origin")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")

# Warnings that describe a state the owner chose rather than a fault. They are
# printed and named, but they never turn doctor's "ok" off: shadow mode is how an
# install is tested, and doctor must still read healthy while it is on.
NON_BLOCKING = frozenset({"settings.shadow"})


def _hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))


def _hermes(*args: str, timeout: float = 30, stdin: str | None = None) -> tuple[int, str, str]:
    """(returncode, stdout, stderr); 127 = no hermes on PATH, 124 = timed out.
    An argv list, never a shell: message bodies go in on ``stdin``."""
    exe = shutil.which("hermes")
    if not exe:
        return 127, "", "hermes not found on PATH"
    try:
        p = subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout,
                           input=stdin if stdin is not None else "")
    except subprocess.TimeoutExpired:
        return 124, "", f"hermes {' '.join(args)} timed out"
    except OSError as e:
        return 126, "", f"{type(e).__name__}: {e}"
    return p.returncode, p.stdout or "", p.stderr or ""


def _last_line(*texts: str) -> str:
    for t in texts:
        lines = [l for l in (t or "").strip().splitlines() if l.strip()]
        if lines:
            return lines[-1].strip()
    return ""


def _parse_cron_text(out: str) -> list[dict]:
    """Best effort over the human `hermes cron list` output: a job header line
    `<id> [state]` followed by indented `Key: value` lines."""
    jobs: list[dict] = []
    for raw in _ANSI.sub("", out).splitlines():
        head = re.match(r"^\s*([A-Za-z0-9_.-]{4,})\s+\[[^\]]*\]", raw)
        if head:
            jobs.append({"id": head.group(1)})
            continue
        kv = re.match(r"^\s+([A-Za-z][A-Za-z _-]*?)\s*:\s+(.*\S)\s*$", raw)
        if kv and jobs:
            jobs[-1][re.sub(r"[\s-]+", "_", kv.group(1).strip().lower())] = kv.group(2)
    return jobs


def _list_cron_jobs() -> tuple[list[dict] | None, str]:
    """(jobs, error). Reads Hermes' own job store first: it is the source the CLI
    renders, it carries the real field names, and it includes disabled jobs. The
    CLI is only a fallback for stores we cannot read."""
    store = _hermes_home() / "cron" / "jobs.json"
    try:
        doc = json.loads(store.read_text(encoding="utf-8"))
        jobs = doc.get("jobs") if isinstance(doc, dict) else doc
        if isinstance(jobs, dict):
            jobs = list(jobs.values())
        if isinstance(jobs, list):
            return [j for j in jobs if isinstance(j, dict)], ""
    except (OSError, ValueError):
        pass
    rc, out, err = _hermes("cron", "list", "--json")
    if rc == 127:
        return None, err
    if rc == 0:
        try:
            doc = json.loads(out)
        except ValueError:
            doc = None
        jobs = doc.get("jobs") if isinstance(doc, dict) else doc
        if isinstance(jobs, list):
            return [j for j in jobs if isinstance(j, dict)], ""
    rc, out, err = _hermes("cron", "list")
    if rc != 0:
        return None, _last_line(err, out) or f"hermes cron list exited {rc}"
    return _parse_cron_text(out), ""


def _norm_job(j: dict) -> dict:
    def g(*keys):
        for k in keys:
            v = j.get(k)
            if v not in (None, "", [], {}):
                return v
        return None

    def s(v) -> str:
        if isinstance(v, list):
            return ",".join(str(x) for x in v)
        return "" if v is None else str(v)

    return {
        "id": s(g("id", "job_id")),
        "name": s(g("name")),
        "prompt": s(g("prompt")),
        "script": s(g("script")),
        "monitor_script": s(g("monitor_script", "monitor", "monitorScript")),
        "deliver": s(g("deliver", "delivery")),
        "failure_deliver": s(g("failure_deliver", "failureDeliver")),
    }


def _is_ours(job: dict) -> bool:
    name = job["name"].lower()
    return ("prompts/review.md" in job["prompt"]
            or Path(job["script"]).name == DIGEST_SCRIPT
            or any(n in name for n in JOB_NAMES))


def _cmd(argv) -> str:
    return " ".join(shlex.quote(a) for a in argv)


def _create_commands() -> list[str]:
    scripts = _hermes_home() / "scripts"
    return [
        f"mkdir -p {shlex.quote(str(scripts))} && cp {shlex.quote(str(PLUGIN_DIR / 'cron'))}/*.py "
        f"{shlex.quote(str(scripts))}/",
        # The prompt is positional on `hermes cron create`; --prompt is not a flag.
        _cmd(["hermes", "cron", "create", "*/15 * * * *",
              f"Read {PLUGIN_DIR / 'prompts' / 'review.md'} and follow it",
              "--name", JOB_NAMES[0], "--monitor-script", WAKE_SCRIPT,
              "--script", DIGEST_SCRIPT, "--deliver", "local",
              "--failure-deliver", "origin"]),
    ]


def _doctor(fix: bool) -> dict:
    checks: list[dict] = []
    suggest: list[str] = []
    # Names of the WARNs this run emitted that must not fail the run (see NON_BLOCKING).
    non_blocking: set[str] = set()

    def check(name: str, status: str, detail: str) -> dict:
        c = {"name": name, "status": status, "detail": detail, "fixed": False}
        checks.append(c)
        return c

    # a. settings
    cur = load_settings()
    for key, env in (("owner_id", "AUTONOMY_OWNER_ID"), ("dm_target", "AUTONOMY_DM_TARGET")):
        if os.environ.get(env) or cur.get(key):
            detail = "set"
            if key == "owner_id":
                n = len(owner_ids())
                if n > 1:
                    detail += f" ({n} identities)"
            check(f"settings.{key}", "OK",
                  detail + (f" (from {env})" if os.environ.get(env) else ""))
        else:
            check(f"settings.{key}", "FAIL",
                  f"missing: run followups.py setup --{key.replace('_', '-')} …")
    defaults = {"timezone": "system local time", "include_groups": "false (DMs only)",
                "dev_log": "false (runs reply [SILENT])"}
    for key, default in defaults.items():
        if key in cur:
            check(f"settings.{key}", "OK", str(cur[key]))
        else:
            check(f"settings.{key}", "OK", f"not set, using default: {default}")

    # silence: always OK. It is a decision in force, not a broken setting — the only
    # thing worth saying is when it ends and who set it. The reason is left out on
    # purpose: it is free text, and doctor's output stays a fixed shape.
    st = silence.effective(connect(), _now())
    if st:
        check("silence", "OK", f"silenced until {_iso(st['until'])} ({st['source']})")
    else:
        check("silence", "OK", "not silenced")

    # settings.shadow: a WARN, and the only one that never counts against ok. Being
    # in shadow is a deliberate state the owner set (test container), not a fault —
    # flipping it off is their call, so --fix leaves it alone and only names the
    # command that would end it. Non-blocking names are collected here and skipped
    # by the ok computation below, which keeps the "not ok" exit code honest about
    # real faults while the shadow warning stays visible.
    if shadow_on():
        c = check("settings.shadow", "WARN",
                  "shadow mode: nothing is delivered; messages go to outbox/")
        non_blocking.add(c["name"])
        suggest.append(f"python3 {shlex.quote(str(PLUGIN_DIR / 'scripts' / 'followups.py'))} setup --no-shadow")
    else:
        check("settings.shadow", "OK", "false")

    # b. the cron job(s) this plugin owns
    raw, err = _list_cron_jobs()
    jobs: list[dict] = []
    if raw is None:
        check("cron", "FAIL", f"cannot list cron jobs: {err}")
    else:
        jobs = [j for j in (_norm_job(r) for r in raw) if _is_ours(j)]
        if not jobs:
            check("cron", "WARN", "no follow-up cron job found: nothing will ever run. Create it with "
                                  "the commands below")
            suggest += _create_commands()
        elif len(jobs) > 1:
            check("cron", "WARN", f"{len(jobs)} follow-up jobs found ({', '.join(j['id'] for j in jobs)}): "
                                  "the review runs once per job. Remove the extras with "
                                  "hermes cron remove <id>")
        else:
            check("cron", "OK", f"job {jobs[0]['id']} ({jobs[0]['name'] or 'unnamed'})")

    # c. each job
    scripts = _hermes_home() / "scripts"
    for job in jobs:
        jid = job["id"] or "?"
        broken: list[dict] = []
        if job["monitor_script"]:
            check(f"job {jid}: monitor_script", "OK", job["monitor_script"])
        else:
            broken.append(check(f"job {jid}: monitor_script", "WARN",
                                "no monitor script: the agent runs unconditionally every 15 minutes"))
        deliver = job["deliver"].strip().lower()
        if deliver == "local":
            check(f"job {jid}: deliver", "OK", "local")
        elif not deliver:
            check(f"job {jid}: deliver", "OK", "not reported by hermes; its default applies")
        else:
            broken.append(check(f"job {jid}: deliver", "WARN",
                                f"deliver={job['deliver']}: every normal run posts its final reply to "
                                "that chat; use local"))
        for field in ("script", "monitor_script"):
            val = job[field]
            if not val:
                continue
            path = Path(val).expanduser()
            path = path if path.is_absolute() else scripts / path
            if path.exists():
                check(f"job {jid}: {field} file", "OK", str(path))
            else:
                check(f"job {jid}: {field} file", "FAIL",
                      f"{path} does not exist: the job fails every run. Copy the helpers back")
                suggest.append(_create_commands()[0])
        if not broken:
            continue
        edit = ["hermes", "cron", "edit", jid, *FIX_ARGS]
        # Pointing the job at a monitor script that is not there would make every
        # run fail (and --failure-deliver origin would then post that every 15 min).
        wake_ok = (scripts / WAKE_SCRIPT).exists()
        if not fix or not job["id"] or not wake_ok:
            if not wake_ok:
                suggest.append(_create_commands()[0])
            suggest.append(_cmd(edit))
            continue
        rc, out, err = _hermes(*edit[1:])
        for c in broken:
            c["fixed"] = rc == 0
            c["detail"] += (f" — fixed: {_cmd(edit)}" if rc == 0 else
                            f" — fix failed ({_last_line(err, out) or f'exit {rc}'}): {_cmd(edit)}")
        if rc != 0:
            suggest.append(_cmd(edit))

    # A WARN in NON_BLOCKING names a state the owner turned on (shadow), not a fault:
    # it is reported, but it must not fail the run while the install is otherwise
    # healthy. Everything else keeps the old rule: OK, or WARN that --fix repaired.
    ok = all(c["status"] == "OK" or c["fixed"]
             or (c["status"] == "WARN" and c["name"] in non_blocking)
             for c in checks)
    return {"ok": ok, "checks": checks, "jobs": jobs,
            "suggested_commands": list(dict.fromkeys(suggest))}


def cmd_doctor(args) -> int:
    rep = _doctor(fix=args.fix)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False))
    else:
        for c in rep["checks"]:
            status = "FIXED" if c["fixed"] else c["status"]
            print(f"[{status:<5}] {c['name']}: {c['detail']}")
        if rep["suggested_commands"]:
            print("\nRun:" if not args.fix else "\nCould not fix automatically; run:")
            for cmd in rep["suggested_commands"]:
                print(f"  {cmd}")
            if not args.fix and any(" cron edit " in c for c in rep["suggested_commands"]):
                print("  (or: followups.py doctor --fix)")
        print("\nok" if rep["ok"] else "\nnot ok")
    return 0 if rep["ok"] else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--now", default="", metavar="SPEC",
                   help="fake clock for testing/replay: 'now', an ISO time, an epoch, "
                        "or an offset like +3h / -90m / +2d (default: AUTONOMY_FAKE_NOW, "
                        "then the real clock)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("digest")
    d.add_argument("--hours", type=float, default=0)
    d.set_defaults(fn=cmd_digest)

    a = sub.add_parser("add")
    a.add_argument("--key", required=True)
    a.add_argument("--kind", required=True)
    a.add_argument("--why", required=True, help="care|utility|risk|curiosity")
    a.add_argument("--subject", required=True)
    a.add_argument("--quote", default="")
    a.add_argument("--hint", default="")
    a.add_argument("--revisit-at", required=True, help="ISO time, 'now', '+12h', '+2d'")
    a.add_argument("--contract", default="",
                   help="how often it may be spoken: open (default, the revisit decides) | "
                        "notice (told once, never again) | reminder (said once, asked once)")
    a.set_defaults(fn=cmd_add)

    rm = sub.add_parser("remind", help="register a reminder job: said once, asked once")
    rm.add_argument("--key", required=True,
                    help="a stable identifier; reusing it updates the same item")
    rm.add_argument("--subject", required=True)
    rm.add_argument("--at", default="+2h",
                    help="when to come back (default +2h; 'now', '+12h', '+2d', ISO)")
    rm.add_argument("--contract", default="reminder",
                    help="reminder (default: said once, asked once) | notice (told "
                         "once, never again)")
    rm.add_argument("--why", default="", help="care|utility|risk|curiosity (default care)")
    rm.add_argument("--kind", default="", help="free-form label (default: the contract)")
    rm.add_argument("--quote", default="")
    rm.add_argument("--hint", default="")
    rm.add_argument("--told", action="store_true",
                    help="the job already said this itself: record that first send, so "
                         "the promise counts it (a notice is then never due again)")
    rm.add_argument("--text", default="",
                    help="what was said (with --told; default: the subject)")
    rm.set_defaults(fn=cmd_remind)

    l = sub.add_parser("list")
    l.add_argument("--all", action="store_true")
    l.set_defaults(fn=cmd_list)

    u = sub.add_parser("due")
    u.add_argument("--at", default="")
    u.set_defaults(fn=cmd_due)

    ck = sub.add_parser("checked")
    ck.add_argument("id", type=int)
    ck.add_argument("--snooze", default="", help="next revisit, e.g. +1d")
    ck.set_defaults(fn=cmd_checked)

    se = sub.add_parser("sent")
    se.add_argument("id", type=int)
    se.add_argument("--msg-id", default="", help="message_id from `hermes send --json`")
    se.add_argument("--text", default="", help="the message body as sent")
    se.set_defaults(fn=cmd_sent)

    sd = sub.add_parser("send")
    sd.add_argument("--ids", required=True, help="followup ids covered by this DM, e.g. 12,15")
    sd.add_argument("--text-file", default="-", help="message body (default: stdin)")
    sd.set_defaults(fn=cmd_send)

    oc = sub.add_parser("outcome")
    oc.add_argument("id", type=int)
    oc.add_argument("--value", required=True,
                    help="accepted|ignored|annoyed|useless|unknown")
    oc.set_defaults(fn=cmd_outcome)

    su = sub.add_parser("setup")
    su.add_argument("--owner-id", default="",
                    help="your user id(s); comma-separated for several channels "
                         "(app, WeChat, QQ, ...)")
    su.add_argument("--dm-target", default="")
    su.add_argument("--timezone", default="", help="IANA name, e.g. Asia/Shanghai")
    su.add_argument("--include-groups", action=argparse.BooleanOptionalAction, default=None,
                    help="also read group/thread/forum/channel sessions (other members' "
                         "messages included); default off")
    su.add_argument("--dev-log", action=argparse.BooleanOptionalAction, default=None,
                    help="write a developer log as each run's final reply (internal "
                         "testing); default off = final reply is [SILENT]")
    su.add_argument("--silence-tool", action=argparse.BooleanOptionalAction, default=None,
                    help="register the stay_silent tool for the review agent; "
                         "the silence itself stays available either way")
    su.add_argument("--shadow", action=argparse.BooleanOptionalAction, default=None,
                    help="shadow mode: same review, nothing is delivered — what would "
                         "be sent goes to outbox/ (default off; turn off with --no-shadow)")
    su.set_defaults(fn=cmd_setup)

    dmt = sub.add_parser("dm-target")
    dmt.set_defaults(fn=cmd_dm_target)

    mk = sub.add_parser("mark")
    mk.add_argument("--capture", action="store_true")
    mk.add_argument("--sent", action="store_true")
    mk.set_defaults(fn=cmd_mark)

    cl = sub.add_parser("close")
    cl.add_argument("id", type=int)
    cl.add_argument("--note", default="")
    cl.set_defaults(fn=cmd_close)

    ap_ = sub.add_parser("apply")
    ap_.add_argument("--file", default="", help="apply JSON (default: stdin)")
    ap_.set_defaults(fn=cmd_apply)

    w = sub.add_parser("watermark")
    w.add_argument("--set", default="")
    w.set_defaults(fn=cmd_watermark)

    wy = sub.add_parser("why")
    wy.set_defaults(fn=cmd_why)

    lg = sub.add_parser("log")
    lg.add_argument("--timeline", action="store_true",
                    help="merge the shadow outbox and the review log, newest first")
    lg.add_argument("--days", type=int, default=7,
                    help="how many days back --timeline goes (default 7)")
    lg.set_defaults(fn=cmd_log)

    sl = sub.add_parser("silence",
                        help="set / extend / clear the silence: no DM may go out until then")
    sl.add_argument("--for", dest="f", default="",
                    help="how long, e.g. 30m, 2h, 3d (default 30 minutes, no upper limit)")
    sl.add_argument("--until", default="", help="ISO time instead of a duration")
    sl.add_argument("--reason", default="", help="why it is quiet, for the audit log")
    sl.add_argument("--persist", action="store_true",
                    help="also keep it in settings.json so a restart does not lose it")
    sl.add_argument("--clear", action="store_true",
                    help="lift the silence this caller owns (never the owner's)")
    sl.add_argument("--source", choices=("model", "owner"), default="model",
                    help="whose silence this is: only the /followups command passes owner")
    sl.add_argument("--owner-resume", action="store_true",
                    help="owner lifted everything: clears both sources and the persisted copy")
    sl.set_defaults(fn=cmd_silence)

    sh = sub.add_parser("shadow", help="is shadow mode on? (setup --shadow switches it)")
    sh.set_defaults(fn=cmd_shadow)

    dr = sub.add_parser("doctor")
    dr.add_argument("--fix", action="store_true",
                    help="edit matching cron jobs in place (monitor script, deliver local)")
    dr.add_argument("--json", action="store_true")
    dr.set_defaults(fn=cmd_doctor)

    args = ap.parse_args()
    global _NOW_OVERRIDE
    if args.now:
        # --now beats the environment: it is the explicit ask of this one run, and an
        # offset inside it counts from the real clock, the only one known yet.
        _NOW_OVERRIDE = _parse_spec(args.now)
    rc = args.fn(args)
    return rc if isinstance(rc, int) else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        sys.exit(0)
