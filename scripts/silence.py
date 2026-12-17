#!/usr/bin/env python3
"""One silence state, two sources, every send path reads it.

A "silence" is the agent saying *I am not going to DM for a while* — not "I have
nothing to say about this one item". It is orthogonal to the other send gates:
night, cooldown and mute decide whether *this* message may go out now; a silence
says no message of any kind may go out until a time that is already on the clock.

Two sources, stored separately:

- ``model`` — the review agent called ``stay_silent`` / ``followups.py silence``
  during a run. The agent may clear its own silence again, but never an owner's.
- ``owner`` — the owner typed ``/followups pause``. Only the owner can lift it.

The effective silence is the *latest* one that has not expired, so a model that
silences itself for an hour cannot shorten an owner pause that runs to tonight,
and an owner pause always beats whatever the model did in the meantime.

Stdlib only, and deliberately free of ``followups``: the plugin entry, the CLI
and the wake monitor all import this file, so anything importing this must not
drag the whole board in.
"""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime

# Prototype value, kept only so an old ``--for 6h`` reads like it used to.
DEFAULT_FOR_HOURS = 6
# Bare ``silence`` = one full wake cycle plus margin, not "the rest of the day".
SILENCE_DEFAULT_S = 30 * 60

MODEL_KEY = "silence_model"
OWNER_KEY = "silence_owner"
SOURCES = ("model", "owner")

# 90m / 2h / 3d / 45s, case-insensitive, optional whitespace.
_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd])\s*$", re.I)


def parse_duration(text) -> float | None:
    """Seconds for ``90m`` / ``2h`` / ``3d`` / ``45s``, or a bare number of seconds.

    None when it is not any of those: a duration with an unknown unit is not a
    duration, and the caller must say so rather than guess."""
    if text is None:
        return None
    if isinstance(text, bool):
        return None
    if isinstance(text, (int, float)):
        return float(text) if text > 0 else None
    if not isinstance(text, str):
        return None
    m = _DURATION.match(text)
    if not m:
        return None
    n = float(m.group(1))
    unit = m.group(2).lower()
    secs = n * {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}[unit]
    if secs <= 0:
        return None
    return secs


def parse_spec(now: float, *, for_s: float | None = None,
               until_iso: str | None = None,
               default_s: float = SILENCE_DEFAULT_S) -> float:
    """The absolute time the silence runs until.

    ``--until`` wins over ``--for``; neither given means ``default_s``. Raises
    ValueError on anything the caller cannot act on: a duration that does not
    parse, or a time that is not in the future.
    """
    if until_iso:
        try:
            d = datetime.fromisoformat(str(until_iso))
        except ValueError:
            raise ValueError(f"until: cannot read {str(until_iso)!r} as an ISO time")
        if d.tzinfo is None:
            d = d.replace(tzinfo=datetime.now().astimezone().tzinfo)
        when = d.timestamp()
        if when <= now:
            raise ValueError(f"until: {str(until_iso)!r} is not in the future")
        return when
    secs = parse_duration(for_s) if for_s else default_s
    if for_s and secs is None:
        raise ValueError(f"for: cannot read {str(for_s)!r} as a duration "
                         "(e.g. 45m, 90m, 2h, 3d)")
    if secs is None or secs <= 0:
        raise ValueError("for: the duration must be positive")
    return now + secs


def _live(state, now: float) -> dict | None:
    """A stored state, or None when it has expired / is not a state at all."""
    if isinstance(state, str) and state.strip():
        try:
            state = json.loads(state)
        except ValueError:
            return None
    if not isinstance(state, dict):
        return None
    try:
        until = float(state.get("until"))
    except (TypeError, ValueError):
        return None
    if not until or until <= now:
        return None
    src = state.get("source")
    return {"until": until,
            "source": src if src in SOURCES else "",
            "reason": str(state.get("reason") or ""),
            "at": float(state.get("at") or now)}


def resolve(now: float, model, owner) -> dict | None:
    """The silence in force at ``now`` (the later of the two), or None.

    ``model`` / ``owner`` are the stored states (dicts or the JSON strings the
    kv table hands back). Nothing here re-derives expiry: both are expired-checked
    the same way, then the later one wins.
    """
    best = None
    for src in SOURCES:
        raw = model if src == "model" else owner
        live = _live(raw, now)
        if live is not None and (best is None or live["until"] > best["until"]):
            best = live
    return best


def effective(conn, now: float | None = None) -> dict | None:
    """Read both keys off a board and resolve them: the silence in force now."""
    now = time.time() if now is None else now
    m = conn.execute("SELECT v FROM kv WHERE k=?", (MODEL_KEY,)).fetchone()
    o = conn.execute("SELECT v FROM kv WHERE k=?", (OWNER_KEY,)).fetchone()
    return resolve(now, m["v"] if m else None, o["v"] if o else None)


def restore(conn, persisted, now: float | None = None) -> dict | None:
    """Put a persisted silence back on the board: the other half of ``--persist``.

    settings.json is the only copy that outlives the database (a rebuilt board, a
    migrated install), so writing it without ever reading it back is a promise
    nobody keeps. This runs on every connect and is a no-op unless the persisted
    entry is still in the future and *later* than what the board already holds —
    an expired copy never revives, and a fresh CLI call is never overwritten.

    Returns the state that was written, or None when nothing changed.
    """
    now = time.time() if now is None else now
    live = _live(persisted, now)
    if live is None:
        return None
    key = MODEL_KEY if live["source"] == "model" else OWNER_KEY
    row = conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
    current = _live(row["v"] if row else None, now)
    if current is not None and current["until"] >= live["until"]:
        return None
    store(conn, key, {"until": live["until"], "reason": live["reason"],
                      "at": live["at"]}, now)
    return live


def store(conn, key: str, state: dict | None, now: float | None = None) -> None:
    """Write one source's state to a board (``state=None`` clears it).

    The caller passes its own key: a model calling the CLI writes ``MODEL_KEY``,
    and only the owner's chat command writes ``OWNER_KEY``. This module never
    decides on whose behalf it is being called.
    """
    if key not in (MODEL_KEY, OWNER_KEY):
        raise ValueError(f"key must be {MODEL_KEY!r} or {OWNER_KEY!r}, got {key!r}")
    now = time.time() if now is None else now
    if state is None:
        payload = ""
    else:
        st = dict(state)
        st["source"] = "model" if key == MODEL_KEY else "owner"
        st.setdefault("at", now)
        payload = json.dumps(st, ensure_ascii=False)
    conn.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                 (key, payload))


def describe(state: dict | None, now: float | None = None, tz=None) -> str:
    """One line for doctor / /followups: what is silenced until, by whom, why."""
    if not state:
        return "not silenced"
    now = time.time() if now is None else now
    fmt = datetime.fromtimestamp(state["until"], tz) if tz else \
        datetime.fromtimestamp(state["until"]).astimezone()
    txt = f"until {fmt:%Y-%m-%d %H:%M} ({state.get('source') or '?'}"
    if state.get("reason"):
        txt += f": {state['reason']}"
    return f"{txt}) in {max(0, int(state['until'] - now))}s"


def _main() -> int:
    """Hand test: print the defaults and parse a duration. Read-only.

    It never opens the board: the module has to stay free of followups
    (followups imports this file, so a top-level import here would be a cycle).
    Use `followups.py silence` for the live state."""
    print(json.dumps({
        "default_seconds": SILENCE_DEFAULT_S,
        "prototype_hours": DEFAULT_FOR_HOURS,
        "sources": list(SOURCES),
        "parse_90m": parse_duration("90m"),
        "parse_garbage": parse_duration("soon"),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(_main())