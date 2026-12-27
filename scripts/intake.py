"""多通道消息清洗与增量读取 + 系统 cron fires 检测（只读 Hermes 数据）。"""
import json
import sqlite3
from pathlib import Path

from board import (from_iso, is_owner_user, jobs_path, load_settings, state_db_path,
                   to_iso)

NOISE_PREFIXES = ("[CONTEXT COMPACTION", "[INTERNAL", "[ASYNC", "[Cron delivery:", "[Cronjob ", "[后台留意递话", "[IMPORTANT:")
EXCLUDED_SOURCES = ("cron", "subagent", "oneshot", "api_server", "local_cron")


def clean_user_text(raw):
    """剥离 OOB 与 Gateway origin 壳，返回 (真实平台或 None, 清洗文本或 None)。"""
    if not raw or not isinstance(raw, str):
        return None, None
    s = raw.strip()
    for _ in range(3):
        ns = s
        if ns.startswith("[OUT-OF-BAND USER MESSAGE"):
            nl = ns.find("\n")
            s = ns[nl + 1:] if nl >= 0 else ""
        ns = s.strip()
        if ns.endswith("[/OUT-OF-BAND USER MESSAGE]"):
            s = ns[:-len("[/OUT-OF-BAND USER MESSAGE]")].strip()
        if s == ns:
            break
    lines = s.splitlines()
    out, origin, i = [], None, 0
    while i < len(lines):
        st = lines[i].strip()
        if st.startswith("Gateway message origin"):
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines):
                try:
                    obj = json.loads(lines[j].strip())
                    if isinstance(obj, dict):
                        if obj.get("platform"):
                            origin = str(obj["platform"]).strip() or origin
                        i = j + 1
                        while i < len(lines) and (not lines[i].strip() or lines[i].strip().startswith("Do not guess a reply destination")):
                            i += 1
                        continue
                except Exception:
                    pass
            i += 1
            continue
        if st.startswith("Do not guess a reply destination") and origin is not None:
            i += 1
            continue
        out.append(lines[i])
        i += 1
    text = "\n".join(out).strip()
    if not text or text == "[SILENT]" or any(text.startswith(p) for p in NOISE_PREFIXES):
        return origin, None
    return origin, text


def _ro_conn(path: Path):
    if not path.is_file():
        return None
    try:
        c = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA query_only = ON")
        return c
    except sqlite3.Error:
        return None


def _allowed_sessions(c, settings) -> dict:
    out = {}
    try:
        rows = c.execute("SELECT id, source, user_id, chat_type FROM sessions").fetchall()
    except sqlite3.Error:
        return out
    inc_group = bool(settings.get("include_groups"))
    for r in rows:
        src = (r["source"] or "").strip()
        ct = (r["chat_type"] or "").strip().lower()
        if src in EXCLUDED_SOURCES:
            continue
        if ct != "dm" and not (inc_group and ct == "group"):
            continue
        if not is_owner_user(r["user_id"], settings):
            continue
        out[r["id"]] = dict(r)
    return out


def _query_rows(settings, start_ts, end_ts, roles, limit=None):
    c = _ro_conn(state_db_path())
    if c is None:
        return []
    try:
        sessions = _allowed_sessions(c, settings)
        if not sessions:
            return []
        ph = ",".join("?" for _ in roles)
        q = f"SELECT id, session_id, role, content, timestamp FROM messages WHERE timestamp > ? AND timestamp <= ? AND role IN ({ph}) ORDER BY timestamp ASC, id ASC"
        rows = c.execute(q, (start_ts, end_ts, *roles)).fetchall()
    except sqlite3.Error:
        return []
    finally:
        c.close()
    out = []
    seen_ids, seen_content = set(), set()
    for r in rows:
        s = sessions.get(r["session_id"])
        if not s or not r["content"] or r["id"] in seen_ids:
            continue
        raw = r["content"].strip()
        if r["role"] == "user":
            origin, text = clean_user_text(raw)
            if not text:
                continue
            src = origin or s["source"] or "local"
        else:
            if raw == "[SILENT]" or any(raw.startswith(p) for p in NOISE_PREFIXES):
                continue
            origin, text = None, raw
            src = s["source"] or "local"
        ckey = (r["role"], int(float(r["timestamp"])), text)
        if ckey in seen_content:
            continue
        seen_ids.add(r["id"])
        seen_content.add(ckey)
        out.append({"id": r["id"], "ts": float(r["timestamp"]), "role": r["role"], "src": src, "text": text[:1000]})
        if limit and len(out) >= limit:
            break
    return out


def fetch_messages(settings, watermark: float, now: float, hours=None, limit=200):
    """返回 (展示消息列表, 建议 next_watermark)。截断显示也推进到最后真实消息。"""
    since = (now - float(hours) * 3600) if hours else watermark
    rows = _query_rows(settings, since, now, ("user", "assistant"))
    max_ts = max((r["ts"] for r in rows), default=now if not rows else watermark)
    next_wm = min(now, max(watermark, max_ts))
    shown = rows[-limit:]
    msgs = [{"id": r["id"], "t": to_iso(r["ts"], settings), "role": r["role"], "src": r["src"], "text": r["text"]} for r in shown]
    return msgs, next_wm


def owner_messages_between(settings, start_ts, end_ts, limit=5) -> list:
    rows = _query_rows(settings, float(start_ts or 0), end_ts, ("user",))
    return [{"t": to_iso(r["ts"], settings), "ts": r["ts"], "src": r["src"], "text": r["text"]} for r in rows[-limit:]]


def count_new_owner_messages(settings, watermark: float, now: float) -> int:
    rows = _query_rows(settings, float(watermark or 0), now, ("user",), limit=1)
    return len(rows)


def last_owner_message_ts(settings, now: float) -> float:
    """最近一条非 cron/非系统的主人 user 消息时间戳（只读 state.db，失败返回 0）。"""
    c = _ro_conn(state_db_path())
    if c is None:
        return 0.0
    try:
        sessions = _allowed_sessions(c, settings)
        if not sessions:
            return 0.0
        sids = list(sessions.keys())
        ph = ",".join("?" for _ in sids)
        rows = c.execute(
            f"SELECT content, timestamp FROM messages WHERE role='user' AND timestamp <= ? "
            f"AND session_id IN ({ph}) ORDER BY timestamp DESC, id DESC LIMIT 1000",
            (float(now), *sids)).fetchall()
        for r in rows:
            if not r["content"]:
                continue
            raw = str(r["content"]).strip()
            if not raw:
                continue
            _, text = clean_user_text(raw)
            if text:
                return float(r["timestamp"])
        return 0.0
    except sqlite3.Error:
        return 0.0
    finally:
        c.close()


def known_owner_user_ids(settings=None) -> set:
    s = settings or load_settings()
    c = _ro_conn(state_db_path())
    if c is None:
        return set()
    try:
        return {r["user_id"] for r in _allowed_sessions(c, s).values() if r["user_id"] and r["chat_type"] == "dm"}
    except sqlite3.Error:
        return set()
    finally:
        c.close()


def _plugin_job(j: dict) -> bool:
    name = str(j.get("name") or "").strip().lower()
    script = str(j.get("script") or "")
    return name.startswith("proactive") or "followup-digest" in script


def _load_jobs():
    p = jobs_path()
    if not p.is_file():
        return {}, False
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
        jobs = doc.get("jobs", []) if isinstance(doc, dict) else doc
        if not isinstance(jobs, list):
            return {}, False
        by_name = {str(j["name"]): j for j in jobs if isinstance(j, dict) and j.get("name") and not _plugin_job(j)}
        return by_name, True
    except Exception:
        return {}, False


def find_cron_fires(conn, settings, now: float) -> list:
    """发现近 lookback 内发出、未处理过的系统 cron 提醒消息。"""
    sdb = state_db_path()
    if not sdb.is_file():
        return []
    seen = {r[0] for r in conn.execute("SELECT fire_id FROM seen_fires").fetchall()}
    jobs_by_name, jobs_ok = _load_jobs()
    lookback = float(settings.get("cron_lookback_hours") or 24) * 3600
    c = _ro_conn(sdb)
    if c is None:
        return []
    out = []
    try:
        rows = c.execute("SELECT id, title, user_id, started_at FROM sessions WHERE source='cron' AND started_at > ? ORDER BY started_at ASC", (now - 2 * 86400,)).fetchall()
        for s in rows:
            title = s["title"] or ""
            if "proactive" in title.lower():
                continue
            job = None
            job_name = title.split(" · ")[0].strip()
            for name, j in jobs_by_name.items():
                if title == name or title.startswith(name + " · "):
                    job = j
                    job_name = name
                    break
            if jobs_ok and jobs_by_name:
                if job is None:
                    continue
            elif not ((s["user_id"] == "cron-owner") and "·" in title):
                continue
            if s["id"] in seen:
                continue
            m = c.execute("SELECT content, timestamp FROM messages WHERE session_id=? AND role='assistant' AND content IS NOT NULL AND TRIM(content) != '' ORDER BY timestamp DESC, id DESC LIMIT 1", (s["id"],)).fetchone()
            if not m:
                continue
            text = (m["content"] or "").strip()
            ts = float(m["timestamp"] or 0)
            if not text or text == "[SILENT]" or "[CRON_FAILURE]" in text:
                continue
            if ts < now - 6 * 3600 or ts < now - lookback or ts <= now - 48 * 3600 or ts > now + 300:
                continue
            out.append({"fire_id": s["id"], "session_id": s["id"], "job_id": job.get("id") if job else None,
                        "job_name": job_name, "delivered_at": ts, "text": text[:1200]})
    except sqlite3.Error:
        return []
    finally:
        c.close()
    out.sort(key=lambda x: x["delivered_at"])
    return out[:20]


def fire_delivered_at(fire_id: str):
    """从 state.db 只读查某个 cron session 最后一条 assistant 消息时间（缓存缺失时兜底）。"""
    c = _ro_conn(state_db_path())
    if c is None:
        return None
    try:
        r = c.execute("SELECT timestamp FROM messages WHERE session_id=? AND role='assistant' ORDER BY timestamp DESC, id DESC LIMIT 1", (fire_id,)).fetchone()
        return float(r[0]) if r and r[0] is not None else None
    except sqlite3.Error:
        return None
    finally:
        c.close()


def parse_iso_safe(text, settings=None):
    try:
        return from_iso(text, settings)
    except Exception:
        return None
