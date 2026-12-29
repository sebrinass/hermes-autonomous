"""便签（notes）分档：短期事实 fact（默认 14 天）/ 长期偏好 pref（默认 30 天）。"""
import datetime as dt
import math

FACT_DAYS = 14
PREF_DAYS = 30
MAX_NOTES = 200
KINDS = ("fact", "pref")


def norm_kind(kind) -> str:
    return "pref" if str(kind or "").strip().lower() == "pref" else "fact"


def init_notes(conn) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, text TEXT, kind TEXT DEFAULT 'fact')")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(notes)").fetchall()}
    if "kind" not in cols:
        conn.execute("ALTER TABLE notes ADD COLUMN kind TEXT DEFAULT 'fact'")
    conn.execute("UPDATE notes SET kind='fact' WHERE kind IS NULL OR LOWER(TRIM(kind)) NOT IN ('fact','pref')")


def add_note(conn, text, now, kind="fact") -> bool:
    s = str(text or "").strip()
    if not s:
        return False
    s, k = s[:200], norm_kind(kind)
    cur = conn.execute("UPDATE notes SET ts=? WHERE LOWER(TRIM(COALESCE(kind,'fact')))=? AND text=?", (now, k, s))
    if cur.rowcount == 0:
        conn.execute("INSERT INTO notes (ts, text, kind) VALUES (?,?,?)", (now, s, k))
    conn.execute("DELETE FROM notes WHERE id NOT IN (SELECT id FROM notes ORDER BY id DESC LIMIT ?)", (MAX_NOTES,))
    return True


def list_notes(conn, limit=50) -> list:
    try:
        lim = max(0, int(limit))
    except (TypeError, ValueError):
        lim = 50
    rows = conn.execute("SELECT id, ts, kind, text FROM notes ORDER BY ts DESC, id DESC LIMIT ?", (lim,)).fetchall()
    return [{"id": r[0], "ts": r[1], "kind": norm_kind(r[2]), "text": r[3]} for r in rows]


def delete_note(conn, note_id) -> bool:
    try:
        nid = int(note_id)
    except (TypeError, ValueError):
        return False
    return conn.execute("DELETE FROM notes WHERE id=?", (nid,)).rowcount > 0


def _days(settings, key, default) -> float:
    raw = (settings or {}).get(key, default)
    if isinstance(raw, bool) or raw is None:
        return float(default)
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return float(default)
    return v if (math.isfinite(v) and v > 0) else float(default)


def recent_notes(conn, limit=12, settings=None, now=None) -> list:
    import board
    s = board.load_settings() if settings is None else settings
    n = board.now_ts() if now is None else float(now)
    fact_days, pref_days = _days(s, "notes_fact_days", FACT_DAYS), _days(s, "notes_pref_days", PREF_DAYS)
    tz = board.tzinfo(s)
    kept = []
    for r in conn.execute("SELECT id, ts, kind, text FROM notes").fetchall():
        if r[1] is None:
            continue
        ts, k = float(r[1]), norm_kind(r[2])
        if ts >= n - (pref_days if k == "pref" else fact_days) * 86400:
            kept.append((ts, r[0], k, r[3]))
    kept.sort(key=lambda x: (x[0], x[1]))
    try:
        lim = max(0, int(limit))
    except (TypeError, ValueError):
        lim = 12
    out = []
    for ts, _, k, text in (kept[-lim:] if lim else []):
        d = dt.datetime.fromtimestamp(ts, tz=tz)
        out.append(f"[长期偏好·{d:%m-%d} 记] {text}" if k == "pref" else f"{d:%m-%d %H:%M} {text}")
    return out
