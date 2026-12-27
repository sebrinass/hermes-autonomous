"""每日节律预算、确定性抖动、纯闲聊 ping 窗口（纯标准库，UTC 时间戳）。"""
import datetime as dt
import hashlib
import json
import math
import random

import board
from board import int_setting, interests_list, kv_float, kv_json, kv_set, log_event, tzinfo  # noqa: F401
from gates import day_start_ts, is_night, is_silenced
from intake import last_owner_message_ts

DEFAULT_SALT = "hermes-autonomy-default-salt"
CHAT_BUDGET_NOTE = "非正事主动开口上限；正事(utility/系统提醒回音)不占预算；预算只是上限，可 0 条"


def _num(settings, key, default, lo, hi) -> float:
    raw = (settings or {}).get(key, default)
    try:
        v = float(default if isinstance(raw, bool) else raw)
    except (TypeError, ValueError):
        v = float(default)
    return max(float(lo), min(float(hi), v))


def _detail(raw) -> dict:
    try:
        d = json.loads(raw or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _send_events(conn) -> list:
    rows = conn.execute("SELECT ts, detail FROM events WHERE kind='send' AND ts IS NOT NULL ORDER BY ts ASC, id ASC").fetchall()
    return [(float(r[0]), _detail(r[1])) for r in rows]


def _reverted_ids(conn) -> set:
    out = set()
    for r in conn.execute("SELECT detail FROM events WHERE kind='send_reverted'").fetchall():
        did = _detail(r[0]).get("delivery_id")
        if isinstance(did, str) and did:
            out.add(did)
    return out


def _charged_events(conn) -> list:
    rev = _reverted_ids(conn)
    out = []
    for ts, d in _send_events(conn):
        if d.get("charged") is True and d.get("delivery_id") not in rev:
            out.append((ts, d))
    return out


def charged_sends_today(conn, settings, now) -> int:
    day0 = day_start_ts(settings, now)
    return sum(1 for ts, _ in _charged_events(conn) if ts >= day0)


def budget_state(conn, settings, now) -> dict:
    mx = int_setting(settings, "daily_chat_max", 2, 0, 2)
    evs = _charged_events(conn)
    day0 = day_start_ts(settings, now)
    used = sum(1 for ts, _ in evs if ts >= day0)
    gap_min = _num(settings, "chat_min_gap_minutes", 90, 0, 1440)
    last = max((ts for ts, _ in evs), default=None)
    need = gap_min * 60.0
    if last is None:
        gap_ok, rem = True, 0
    else:
        elapsed = max(0.0, now - last)
        gap_ok = elapsed >= need
        rem = 0 if gap_ok else int(math.ceil(need - elapsed))
    return {"max": mx, "used": used, "left": max(0, mx - used), "min_gap_minutes": gap_min,
            "last_charged_at": last, "gap_ok": gap_ok, "gap_remaining_s": rem}


def charge_gate(conn, settings, now):
    st = budget_state(conn, settings, now)
    if st["left"] <= 0:
        return False, "daily_budget"
    if not st["gap_ok"]:
        return False, "chat_gap"
    return True, None


def jitter_seconds(key, date_str, max_minutes) -> float:
    if float(max_minutes or 0) <= 0:
        return 0.0
    h = hashlib.sha256(f"{key}:{date_str}:jitter".encode("utf-8")).hexdigest()
    return int(h[:8], 16) / 0xFFFFFFFF * (float(max_minutes) * 60.0)


def apply_jitter(ts, key, settings, now) -> float:
    dstr = dt.datetime.fromtimestamp(now, tz=tzinfo(settings)).strftime("%Y-%m-%d")
    return float(ts) + jitter_seconds(str(key), dstr, _num(settings, "chat_jitter_minutes", 45, 0, 1440))


def _next_quiet_end(settings, now) -> float:
    q = str(settings.get("quiet_hours") or "23:00-08:00")
    try:
        hh, mm = [int(x) for x in q.split("-")[1].strip().split(":")[:2]]
    except Exception:
        hh, mm = 8, 0
    tz = tzinfo(settings)
    d = dt.datetime.fromtimestamp(now, tz=tz).date() + dt.timedelta(days=1)
    return dt.datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz).timestamp()


def defer_due_charged(conn, settings, now, rows, state) -> list:
    if not rows:
        return []
    tz = tzinfo(settings)
    ids = []
    if state.get("left", 0) <= 0:
        reason = "daily_budget"
        base = _next_quiet_end(settings, now)
        dstr = dt.datetime.fromtimestamp(base, tz=tz).strftime("%Y-%m-%d")
        for r in rows:
            fid = r["id"]
            ts = base + jitter_seconds(fid, dstr, 90)
            conn.execute("UPDATE followups SET revisit_at=? WHERE id=? AND status='active'", (ts, fid))
            ids.append(int(fid))
    elif not state.get("gap_ok", True):
        reason = "chat_gap"
        dstr = dt.datetime.fromtimestamp(now, tz=tz).strftime("%Y-%m-%d")
        base = now + float(state.get("gap_remaining_s") or 0) + 60.0
        for r in rows:
            fid = r["id"]
            ts = base + jitter_seconds(fid, dstr, 15)
            conn.execute("UPDATE followups SET revisit_at=? WHERE id=? AND status='active'", (ts, fid))
            ids.append(int(fid))
    else:
        return []
    if ids:
        log_event(conn, "budget_defer", {"ids": ids, "reason": reason}, now)
    return ids


def ping_day_plan(date_str, settings) -> list:
    salt = (settings.get("outing_salt") or DEFAULT_SALT) + ":ping"
    rng = random.Random(hashlib.sha256(f"{salt}:{date_str}".encode("utf-8")).hexdigest())
    k = rng.choices([0, 1, 2], weights=[35, 40, 25], k=1)[0]
    y, m, d = map(int, date_str.split("-"))
    tz = tzinfo(settings)
    cands = []
    for minute in range(9 * 60, 21 * 60 + 46, 15):
        hh, mm = divmod(minute, 60)
        ts = dt.datetime(y, m, d, hh, mm, tzinfo=tz).timestamp()
        if not is_night(settings, ts):
            cands.append((ts, minute))
    chosen = []
    while k > 0:
        ok = None
        for _ in range(200):
            pick = sorted(rng.sample(cands, k))
            if k == 1 or pick[-1][0] - pick[0][0] >= 4 * 3600:
                ok = pick
                break
        if ok is not None:
            chosen = ok
            break
        k -= 1
    return [(f"{date_str}-p{i}", float(p[0])) for i, p in enumerate(chosen)]


def open_ping_window(conn, settings, now, consume=False):
    if not settings.get("chat_ping") or is_night(settings, now) or is_silenced(conn, now):
        return None
    if not charge_gate(conn, settings, now)[0]:
        return None
    idle_h = _num(settings, "chat_ping_idle_hours", 6, 0, 168)
    last_act = max(kv_float(conn, "last_send", 0.0), last_owner_message_ts(settings, now))
    if now - last_act < idle_h * 3600:
        return None
    dstr = dt.datetime.fromtimestamp(now, tz=tzinfo(settings)).strftime("%Y-%m-%d")
    raw = kv_json(conn, "consumed_pings", {}) or {}
    consumed = {}
    if isinstance(raw, dict):
        for w, v in raw.items():
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if fv >= now - 7 * 86400:
                consumed[w] = fv
    found = None
    for wid, ts in ping_day_plan(dstr, settings):
        if ts <= now < ts + 900 and wid not in consumed:
            found = wid
            break
    if found and consume:
        consumed[found] = float(now)
        kv_set(conn, "consumed_pings", json.dumps(consumed, ensure_ascii=False))
    return found
