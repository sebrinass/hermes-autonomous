"""慢心情：真实互动驱动三档状态（good/normal/low），12 小时最短停留，不写数值分。"""
import json

from board import kv_get, kv_set

STATES = ("good", "normal", "low")
BAND = {"good": "high", "normal": "normal", "low": "low"}
TONES = {
    "high": "心情不错：语气松快一点、可以有精神些，但别浮夸。",
    "normal": "平常：自然口语，简短舒服。",
    "low": "有点蔫：句子短一点、平实一点，正事照样说清楚。",
}
MIN_DWELL_S = 12 * 3600
WINDOW_S = 24 * 3600


def _detail(raw) -> dict:
    try:
        d = json.loads(raw or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _view(state: str) -> dict:
    band = BAND.get(state, "normal")
    return {"state": state, "band": band, "tone_hint": TONES[band]}


def _load_state(conn):
    try:
        d = json.loads(kv_get(conn, "mood_state", "") or "")
    except Exception:
        return None
    if isinstance(d, dict) and d.get("state") in STATES:
        try:
            return {"state": d["state"], "since": float(d.get("since") or 0)}
        except (TypeError, ValueError):
            return {"state": d["state"], "since": 0.0}
    return None


def _save_state(conn, state: str, now: float) -> None:
    kv_set(conn, "mood_state", json.dumps({"state": state, "since": float(now)}, ensure_ascii=False))


def _recent(conn, table, kind_col, kind, now, cols="ts, detail", only_ts=False):
    extra = " AND ts IS NOT NULL" if only_ts else ""
    return conn.execute(f"SELECT {cols} FROM {table} WHERE {kind_col}=? AND ts>=? AND ts<=?{extra}",
                        (kind, now - WINDOW_S, now)).fetchall()


def _desired(conn, now: float, replied_fn=None) -> str:
    for r in _recent(conn, "events", "kind", "close", now):
        if _detail(r["detail"]).get("outcome") == "annoyed":
            return "low"
    if conn.execute("SELECT COUNT(*) FROM send_errors WHERE ts>=? AND ts<=?",
                    (now - WINDOW_S, now)).fetchone()[0] >= 3:
        return "low"
    if replied_fn is not None:
        sends = [float(r["ts"]) for r in _recent(conn, "events", "kind", "send", now, "ts", only_ts=True)]
        for s in sends:
            end = min(s + 4 * 3600, now)
            if end > s and replied_fn(s, end):
                return "good"
        return "normal"
    for r in _recent(conn, "events", "kind", "close", now):
        if _detail(r["detail"]).get("outcome") in ("accepted", "done"):
            return "good"
    return "normal"


def evaluate(conn, settings, now, replied_fn=None):
    if not settings.get("mood"):
        return None
    now = float(now)
    desired = _desired(conn, now, replied_fn)
    st = _load_state(conn)
    if st is None:
        st = {"state": desired, "since": now}
        _save_state(conn, desired, now)
    elif desired != st["state"] and now - st["since"] >= MIN_DWELL_S:
        st = {"state": desired, "since": now}
        _save_state(conn, desired, now)
    return _view(st["state"])


def stored_view(conn, settings):
    """供 sender 使用：不重算状态，只读已存慢状态；无状态按 normal。"""
    if not settings.get("mood"):
        return None
    st = _load_state(conn)
    return _view(st["state"] if st else "normal")
