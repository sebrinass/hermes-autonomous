#!/usr/bin/env python3
"""Shadow mode: the same decision path, a different delivery.

Shadow mode runs everything a real run runs — capture, review, the send gates —
but never hands a message to Hermes. What would have gone out is appended to
``outbox/YYYY-MM-DD.jsonl`` instead, so the owner can read "what it would have
said" in the middle of a real week without a single ping landing.

Lives here rather than in followups.py for the same reason the silence state
does: followups.py is the board and the CLI entry point, and the shadow half
(its switch, its files, their permissions) is a second job that only needs to
be right on its own.

Free of ``followups``, following ``silence.py``: followups.py imports this file,
so anything in here may not drag the whole board in. That costs two small
decisions, both about the things that live in followups.py:

- the plugin data dir is passed in by the caller instead of computed here. The
  one line ``db_path()`` costs there is the ``mkdir`` of the install directory,
  and a switch probe must stay read-only (``followups.py shadow`` creates
  nothing).
- the local date a file is named with is formatted by the caller. Naming a day
  after ``settings.json``'s timezone is followups' job (``local_tz``), and
  duplicating that logic here would let the two drift.

Stdlib only.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path


# The one settings file this module reads, and the only key it looks at.
SETTINGS_NAME = "settings.json"
SHADOW_KEY = "shadow"


def _settings_path() -> Path:
    return (Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
            / "plugin-data" / "hermes-autonomous" / SETTINGS_NAME)


def on() -> bool:
    """Shadow mode: the whole decision path runs, but nothing is delivered — the
    messages would-be sent go to outbox/ instead. settings.shadow (setup
    --shadow) decides; AUTONOMY_SHADOW overrides it either way, so a test
    container can flip an install on or off without editing its settings.

    Reads settings.json itself rather than calling followups.load_settings():
    this module must stay importable from anywhere, and that function reaches
    for the database directory. It is the same file and the same key, so the
    answer never differs from the board's read of it."""
    env = os.environ.get("AUTONOMY_SHADOW", "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True
    try:
        stored = json.loads(_settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return stored.get(SHADOW_KEY) is True


def outbox_dir(data_dir: Path | str) -> Path:
    """<HERMES_HOME>/plugin-data/hermes-autonomous/outbox, mode 0700.

    Created on demand; it is only a directory the plugin itself ever reads or
    writes, so nothing here should be treated as a public inbox. The dir is
    passed in: its only other property is that it sits next to the board, and
    knowing where that is belongs to followups.py."""
    d = Path(data_dir) / "outbox"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:  # pragma: no cover - non-POSIX filesystem
        pass
    return d


def outbox_path(data_dir: Path | str, day: str) -> Path:
    """Today's outbox file (local date, so the owner reads one day at a time).

    Only the path: recording is what creates the file. Split off from
    record_shadow() so a caller can point at the file it would write before
    anything is decided. As before, asking for the path also makes the directory,
    because a line that is about to be written must have somewhere to go. The date
    comes from the caller because it is the install's timezone that names the day,
    not the machine's."""
    return outbox_dir(data_dir) / f"{day}.jsonl"


def record_shadow(ids: list[int], text: str, target: str,
                  *, data_dir: Path | str, day: str, now: float) -> Path:
    """Append one would-be message to the day's outbox; returns that file.

    One append, one close — shadow mode adds nothing the owner has to delete,
    and the line is the exact thing a real send would have delivered. ``now`` is
    when the decision was made (the caller's clock, so a fake clock reaches it);
    ``day`` is the local date it belongs to. Both come from followups.py,
    because a day name is a timezone question this module does not own and its
    clock must not start a second one."""
    ts = float(now)
    p = outbox_path(data_dir, day)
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


def cmd_shadow(_args) -> int:
    """Report the switch as it is read right now (settings or the env override).

    Read-only and deliberately tiny: it is what the review agent and the owner ask
    for, and it must not turn a probe into a decision."""
    print(json.dumps({"on": on()}))
    return 0