"""存储、配置、时间与基础 CRUD（纯标准库，UTF-8）。"""
import datetime as dt
import functools
import json
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo
DEFAULT_INTERESTS = ["天文与航天", "科技与数码新闻", "游戏与二次元", "音乐与乐器", "摄影与影像", "生活见闻与冷知识"]
DEFAULTS = {
    "assistant_name": "助手",
    "owner_name": "主人",
    "deliver_via": "bot_chat",
    "delivery_timeout_s": 20,
    "dm_target": "push",
    "timezone": "Asia/Shanghai",
    "owner_ids": [],
    "multi_channel": True,
    "reminder_echo": True,
    "mood": False,
    "outing": False,
    "include_groups": False,
    "quiet_hours": "23:00-08:00",
    "cooldown_minutes": 25,
    "capture_interval_minutes": 45,
    "share_daily_max": 2,
    "outing_max_per_day": 3,
    "outing_min_gap_hours": 4,
    "daily_chat_max": 2,
    "chat_min_gap_minutes": 90,
    "chat_jitter_minutes": 45,
    "chat_ping": True,
    "chat_ping_idle_hours": 6,
    "interests": DEFAULT_INTERESTS,
    "outing_pool_max": 6,
    "share_weekly_caps": {"repo": 1, "video": 2},
    "cron_lookback_hours": 24,
    "outing_salt": "",
    "strict_owner_ids": False,
}
COLUMNS = {"key": "TEXT", "why": "TEXT", "contract": "TEXT DEFAULT 'notice'", "subject": "TEXT", "quote": "TEXT", "hint": "TEXT", "revisit_at": "REAL", "status": "TEXT DEFAULT 'active'",
           "outcome": "TEXT", "created_at": "REAL", "sent_at": "REAL", "last_sent_at": "REAL", "sent_msg_id": "TEXT", "sent_text": "TEXT", "sends": "INTEGER DEFAULT 0",
           "expires_at": "REAL", "source": "TEXT DEFAULT 'chat'", "source_ref": "TEXT", "origin": "TEXT DEFAULT 'chat'", "share_kind": "TEXT"}
def now_ts() -> float:
    v = os.environ.get("AUTONOMY_NOW")
    return float(v) if v not in (None, "") else time.time()
def hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
def data_dir() -> Path:
    return Path(os.environ.get("AUTONOMY_DATA_DIR") or (hermes_home() / "plugin-data" / "hermes-autonomous"))
def db_path() -> Path:
    return data_dir() / "followups.db"
def settings_path() -> Path:
    return data_dir() / "settings.json"
def state_db_path() -> Path:
    return hermes_home() / "state.db"
def jobs_path() -> Path:
    return hermes_home() / "cron" / "jobs.json"
def plugin_dir() -> Path:
    cand = hermes_home() / "plugins" / "hermes-autonomous"
    if (cand / "scripts" / "followups.py").is_file():
        return cand
    return Path(__file__).resolve().parent.parent
@functools.lru_cache(maxsize=64)
def _tz_by_name(name: str):
    try:
        return ZoneInfo(name)
    except Exception:
        fixed = {"Asia/Shanghai": 8, "Asia/Chongqing": 8, "UTC": 0, "Etc/UTC": 0}
        return dt.timezone(dt.timedelta(hours=fixed.get(name, 8)), name)
def tzinfo(settings):
    name = str((settings or {}).get("timezone") or "Asia/Shanghai")
    return _tz_by_name(name)
def to_iso(ts, settings=None):
    if ts is None:
        return None
    return dt.datetime.fromtimestamp(float(ts), tz=tzinfo(settings or load_settings())).isoformat(timespec="seconds")
def from_iso(text, settings=None):
    s = str(text).strip().replace("Z", "+00:00")
    d = dt.datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=tzinfo(settings or load_settings()))
    return d.timestamp()
def load_settings() -> dict:
    cfg = dict(DEFAULTS)
    p = settings_path()
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update(raw)
        except Exception:
            pass
    return cfg
def save_settings(settings: dict) -> None:
    p = settings_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    merged = dict(DEFAULTS)
    merged.update(settings)
    p.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
def _as_id_list(v) -> list:
    if isinstance(v, str):
        parts = v.split(",")
    elif isinstance(v, (list, tuple)):
        parts = v
    elif v is None:
        return []
    else:
        parts = [v]
    return [str(x).strip() for x in parts if str(x).strip()]
def explicit_owner_ids(settings=None) -> list:
    s = settings or load_settings()
    out = []
    for v in (s.get("owner_ids"), s.get("owner_id"), os.environ.get("AUTONOMY_OWNER_IDS"), os.environ.get("AUTONOMY_OWNER_ID")):
        for x in _as_id_list(v):
            if x not in out:
                out.append(x)
    return out
def is_owner_user(user_id, settings=None) -> bool:
    uid = str(user_id or "").strip()
    if not uid:
        return False
    s = settings or load_settings()
    explicit = explicit_owner_ids(s)
    if uid in explicit:
        return True
    if s.get("strict_owner_ids"):
        return False
    return uid not in ("cron-owner", "api", "system")
def connect() -> sqlite3.Connection:
    p = db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=20)
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn
def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS followups (
        id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, why TEXT,
        contract TEXT DEFAULT 'notice', subject TEXT, quote TEXT, hint TEXT,
        revisit_at REAL, status TEXT DEFAULT 'active', outcome TEXT, created_at REAL,
        sent_at REAL, last_sent_at REAL, sent_msg_id TEXT, sent_text TEXT,
        sends INTEGER DEFAULT 0, expires_at REAL, source TEXT DEFAULT 'chat', source_ref TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_followups_status_rev ON followups(status, revisit_at);
    CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS seen_fires (fire_id TEXT PRIMARY KEY, seen_at REAL);
    CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, text TEXT);
    CREATE TABLE IF NOT EXISTS send_errors (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, ids TEXT, error TEXT);
    CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT, detail TEXT);
    """)
    existing = {r[1] for r in conn.execute("PRAGMA table_info(followups)")}
    had_exp, had_origin = "expires_at" in existing, "origin" in existing
    for col, decl in COLUMNS.items():
        if col not in existing:
            conn.execute(f"ALTER TABLE followups ADD COLUMN {col} {decl}")
    if not had_origin:
        conn.execute("UPDATE followups SET origin='cron' WHERE source='cron' OR source_ref LIKE 'cronfire:%'")
    conn.execute("UPDATE followups SET contract='echo' WHERE contract IN ('reminder','care')")
    conn.execute("UPDATE followups SET contract=CASE WHEN why='care' THEN 'echo' ELSE 'notice' END WHERE contract IS NULL OR contract='' OR contract NOT IN ('notice','echo')")
    conn.execute("UPDATE followups SET last_sent_at=sent_at WHERE last_sent_at IS NULL AND sent_at IS NOT NULL")
    if not had_exp:
        now = now_ts()
        conn.execute("UPDATE followups SET expires_at=MAX(revisit_at, ?) + 7*86400 WHERE status='active' AND expires_at IS NULL AND revisit_at IS NOT NULL", (now,))
    if kv_get(conn, "install_ts") is None:
        kv_set(conn, "install_ts", repr(now_ts()))
    conn.commit()
def _kv_cols(conn) -> tuple:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(kv)").fetchall()}
    return ("key", "value") if "key" in cols else ("k", "v")
def kv_get(conn, key, default=None):
    kc, vc = _kv_cols(conn)
    r = conn.execute(f"SELECT {vc} FROM kv WHERE {kc}=?", (key,)).fetchone()
    return r[0] if r is not None else default
def kv_set(conn, key, value) -> None:
    kc, vc = _kv_cols(conn)
    conn.execute(f"INSERT OR REPLACE INTO kv ({kc}, {vc}) VALUES (?, ?)", (key, str(value)))
def kv_float(conn, key, default=0.0) -> float:
    try: return float(kv_get(conn, key, default))
    except (TypeError, ValueError): return float(default)
def kv_json(conn, key, default=None):
    try: return json.loads(kv_get(conn, key, "") or "")
    except Exception: return default
def deliver_via(settings=None) -> str:
    s = load_settings() if settings is None else settings
    return "push" if s.get("deliver_via") == "push" else "bot_chat"
def delivery_timeout(settings=None) -> int:
    s = load_settings() if settings is None else settings
    try:
        v = float(s.get("delivery_timeout_s", 20))
    except (TypeError, ValueError):
        v = 20.0
    return int(max(0, min(25, v)))
def contract_max(why, contract) -> int:
    return 1 if (why == "share" or contract != "echo") else 2
def parse_time_spec(val, now: float, default_seconds: float, settings=None):
    """解析时间表达式；'no' 返回 None 哨兵，其余永远返回合法时间戳。"""
    if val is None:
        return now + default_seconds
    if isinstance(val, bool):
        return now + default_seconds
    if isinstance(val, (int, float)):
        x = float(val)
        if x <= 0:
            return now + default_seconds
        ts = x if x > 1_000_000_000 else now + x
        return ts if ts >= now + 30 else now + default_seconds
    s = str(val).strip().lower()
    menu = {"30m": 1800, "1h": 3600, "2h": 7200, "4h": 14400, "8h": 28800, "1d": 86400}
    if s == "no":
        return None
    if s in ("now", "0m"):
        return now
    if s in menu:
        return now + menu[s]
    m = re.fullmatch(r"\+\s*(\d+(?:\.\d+)?)\s*([mhd])", s)
    if m:
        unit = {"m": 60, "h": 3600, "d": 86400}[m.group(2)]
        sec = float(m.group(1)) * unit
        if sec > 30 * 86400:
            return now + default_seconds
        ts = now + sec
        return ts if ts >= now + 30 else now + default_seconds
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return parse_time_spec(float(s), now, default_seconds, settings)
    cn = s.rstrip("后")
    cn_map = {"半小时": 1800, "一小时": 3600, "一个小时": 3600, "两小时": 7200, "两个小时": 7200}
    if cn in cn_map:
        return now + cn_map[cn]
    if cn == "明天":
        local = dt.datetime.fromtimestamp(now, tzinfo(tzinfo(settings))).date() + dt.timedelta(days=1)
        return dt.datetime.combine(local, dt.time(10, 0), tzinfo=tzinfo(settings)).timestamp()
    try:
        ts = from_iso(str(val).strip(), settings)
        return ts if ts >= now + 30 else now + default_seconds
    except Exception:
        return now + default_seconds
def default_expires(why, revisit_at) -> float:
    days = 3 if why == "curiosity" else (2 if why == "share" else 7)
    return revisit_at + days * 86400
def calc_expires(val, why, revisit_at, now, settings=None) -> float:
    if val not in (None, "") and not (isinstance(val, str) and val.strip().lower() == "no"):
        ts = parse_time_spec(val, now, default_expires(why, revisit_at) - revisit_at, settings)
        if ts and ts > revisit_at and ts > now:
            return float(ts)
    return default_expires(why, revisit_at)
def insert_followup(conn, item: dict, now: float, settings=None) -> int:
    key = item.get("key") or f"k-{int(now)}-{uuid.uuid4().hex[:10]}"
    source_ref = item.get("source_ref")
    if source_ref:
        r = conn.execute("SELECT id FROM followups WHERE source_ref=? ORDER BY id LIMIT 1", (source_ref,)).fetchone()
        if r:
            return r[0]
    r = conn.execute("SELECT id FROM followups WHERE key=? AND status='active'", (key,)).fetchone()
    if r:
        return r[0]
    cur = conn.execute("""
        INSERT INTO followups (key, why, contract, subject, quote, hint, revisit_at, status, created_at,
            sent_at, last_sent_at, sends, expires_at, source, source_ref, origin, share_kind)
        VALUES (?,?,?,?,?,?,?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (key, item["why"], item["contract"], item["subject"][:500], item.get("quote", "")[:2000],
          item.get("hint", "")[:1000], item["revisit_at"], now, item.get("sent_at"), item.get("last_sent_at"),
          item.get("sends", 0), item["expires_at"], item.get("source", "chat"), source_ref,
          item.get("origin") or "chat", item.get("share_kind")))
    return cur.lastrowid
def log_event(conn, kind, detail, now) -> None:
    text = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
    conn.execute("INSERT INTO events (ts, kind, detail) VALUES (?,?,?)", (now, kind, text[:4000]))
def cleanup_expired(conn, now) -> int:
    cur = conn.execute("UPDATE followups SET status='closed', outcome='expired' WHERE status='active' AND expires_at IS NOT NULL AND expires_at < ?", (now,))
    return cur.rowcount
def add_note(conn, text, now) -> bool:
    s = str(text or "").strip()
    if not s:
        return False
    conn.execute("INSERT INTO notes (ts, text) VALUES (?,?)", (now, s[:200]))
    conn.execute("DELETE FROM notes WHERE id NOT IN (SELECT id FROM notes ORDER BY id DESC LIMIT 200)")
    return True
def recent_notes(conn, limit=12, settings=None) -> list:
    rows = conn.execute("SELECT ts, text FROM notes ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in reversed(rows):
        d = dt.datetime.fromtimestamp(r["ts"], tz=tzinfo(settings or load_settings()))
        out.append(f"{d:%m-%d %H:%M} {r['text']}")
    return out
def close_row(conn, fid: int, outcome: str) -> bool:
    cur = conn.execute("UPDATE followups SET status='closed', outcome=? WHERE id=? AND status='active'", (outcome, fid))
    return cur.rowcount > 0
def silence_until(conn) -> float:
    return kv_float(conn, "silence_until", 0.0)
def set_silence(conn, until, reason="", source="model") -> None:
    kv_set(conn, "silence_until", repr(float(until or 0)))
    kv_set(conn, "silence_reason", reason or "")
    kv_set(conn, "silence_source", source or "model")
def int_setting(settings, key, default, lo, hi) -> int:
    raw = (settings or {}).get(key, default)
    try:
        v = int(float(default if isinstance(raw, bool) else raw))
    except (TypeError, ValueError):
        v = int(default)
    return max(int(lo), min(int(hi), v))
def interests_list(settings) -> list:
    raw = (settings or {}).get("interests")
    if isinstance(raw, str):
        parts = re.split(r"[,，、]", raw)
    elif isinstance(raw, (list, tuple)):
        parts = raw
    else:
        parts = []
    out = []
    for x in parts:
        t = "" if x is None or isinstance(x, (bool, list, tuple, dict, set)) else str(x).strip()
        if t and t not in out:
            out.append(t)
    return out[:20] if out else list(DEFAULT_INTERESTS)
