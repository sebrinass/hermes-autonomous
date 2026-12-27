"""统一硬门（夜间/静默/冷却/目标配置）、冷却与每日计数、随机出门窗口。"""
import datetime as dt
import hashlib
import json
import random

from board import contract_max, int_setting, kv_get, kv_json, kv_set, silence_until, tzinfo


def _hm(text: str) -> int:
    h, m = text.strip().split(":")[:2]
    return int(h) * 60 + int(m)


def is_night(settings, now: float) -> bool:
    q = str(settings.get("quiet_hours") or "23:00-08:00")
    try:
        a, b = q.split("-")
        start, end = _hm(a), _hm(b)
    except Exception:
        start, end = 23 * 60, 8 * 60
    if start == end:
        return False
    d = dt.datetime.fromtimestamp(now, tz=tzinfo(settings))
    cur = d.hour * 60 + d.minute
    return (cur >= start or cur < end) if start > end else (start <= cur < end)


def is_silenced(conn, now: float) -> bool:
    return silence_until(conn) > now


def send_block(conn, settings, now: float):
    """返回 (是否拦截, 原因 night|silenced|cooling|not_configured|None)。"""
    if is_night(settings, now):
        return True, "night"
    if is_silenced(conn, now):
        return True, "silenced"
    try:
        ls = float(kv_get(conn, "last_send", 0) or 0)
    except (TypeError, ValueError):
        ls = 0.0
    cd = float(settings.get("cooldown_minutes") or 0) * 60
    if ls and now - ls < cd:
        return True, "cooling"
    if settings.get("deliver_via") == "push" and not str(settings.get("dm_target") or "").strip():
        return True, "not_configured"
    return False, None


def day_start_ts(settings, now: float) -> float:
    d = dt.datetime.fromtimestamp(now, tz=tzinfo(settings))
    start = dt.datetime(d.year, d.month, d.day, tzinfo=tzinfo(settings))
    return start.timestamp()


def daily_counts(conn, settings, now: float) -> dict:
    rows = conn.execute("SELECT detail FROM events WHERE kind='send' AND ts>=?", (day_start_ts(settings, now),)).fetchall()
    dm, share = 0, 0
    for r in rows:
        dm += 1
        try:
            whys = json.loads(r["detail"] or "{}").get("whys") or []
            share += sum(1 for w in whys if w == "share")
        except Exception:
            pass
    return {"dm_sent_today": dm, "share_sent_today": share}


def item_due(r, now: float) -> bool:
    rev = r["revisit_at"]
    exp = r["expires_at"]
    return (r["status"] == "active" and rev is not None and rev <= now
            and (exp is None or exp > now) and (r["sends"] or 0) < contract_max(r["why"], r["contract"]))


def held_reason(due: bool, why: str, global_reason, settings, share_used: int):
    if not due:
        return False, None
    if global_reason:
        return True, global_reason
    if why == "share" and share_used >= int_setting(settings, "share_daily_max", 2, 0, 100):
        return True, "share_daily_cap"
    return False, None


def is_charged(row) -> bool:
    """非正事（share/care/curiosity/ping）计入每日预算；utility 与 origin=cron 豁免。"""
    try:
        why = row["why"]
    except (KeyError, IndexError, TypeError):
        why = None
    try:
        origin = row["origin"] or "chat"
    except (KeyError, IndexError, TypeError):
        origin = "chat"
    return not (why == "utility" or origin == "cron")


def sendable_due_rows(conn, settings, now: float) -> list:
    rows = [r for r in conn.execute("SELECT * FROM followups WHERE status='active' ORDER BY id").fetchall() if item_due(r, now)]
    share_used = daily_counts(conn, settings, now)["share_sent_today"]
    return [r for r in rows if not (r["why"] == "share" and share_used >= int_setting(settings, "share_daily_max", 2, 0, 100))]


def outing_day_plan(date_str: str, settings) -> list:
    """纯函数：日期+盐确定性生成当天随机 15 分钟对齐出门窗口（允许 0 个）。"""
    salt = settings.get("outing_salt") or "hermes-autonomy-default-salt"
    max_per = int(settings.get("outing_max_per_day") or 3)
    quiet = str(settings.get("quiet_hours") or "23:00-08:00")
    rng = random.Random(hashlib.sha256(f"{salt}:{date_str}:{max_per}:{quiet}".encode()).hexdigest())
    weights = [25, 35, 25, 15]
    k = rng.choices([0, 1, 2, 3], weights=weights, k=1)[0]
    k = max(0, min(k, max_per))
    y, m, d = map(int, date_str.split("-"))
    tz = tzinfo(settings)
    cands = []
    for minute in range(0, 24 * 60, 15):
        hh, mm = divmod(minute, 60)
        ts = dt.datetime(y, m, d, hh, mm, tzinfo=tz).timestamp()
        if not is_night(settings, ts) and 9 * 60 <= minute <= 21 * 60 + 30:
            cands.append((ts, minute))
    chosen = []
    while k > 0:
        ok = None
        for _ in range(200):
            pick = sorted(rng.sample(cands, k))
            if all(pick[i + 1][0] - pick[i][0] >= 3 * 3600 for i in range(k - 1)):
                ok = pick
                break
        if ok is not None:
            chosen = ok
            break
        k -= 1
    return [(f"{date_str}-{i}", float(pair[0])) for i, pair in enumerate(chosen)]


def open_outing_window(conn, settings, now: float, consume=False):
    if not settings.get("outing") or is_night(settings, now) or is_silenced(conn, now):
        return None
    dstr = dt.datetime.fromtimestamp(now, tz=tzinfo(settings)).strftime("%Y-%m-%d")
    consumed = kv_json(conn, "consumed_windows", {}) or {}
    if not isinstance(consumed, dict):
        consumed = {}
    consumed = {k: float(v) for k, v in consumed.items() if isinstance(v, (int, float)) and float(v) >= now - 7 * 86400}
    last_used = max(consumed.values()) if consumed else None
    min_gap = float(settings.get("outing_min_gap_hours") or 4) * 3600
    gap_ok = last_used is None or (now - last_used) >= min_gap
    found = None
    for wid, ts in outing_day_plan(dstr, settings):
        if ts <= now < ts + 900 and wid not in consumed and gap_ok:
            found = wid
            break
    if found and consume:
        consumed[found] = float(now)
        kv_set(conn, "consumed_windows", json.dumps(consumed, ensure_ascii=False))
        today_ids = [w for w in consumed if w.startswith(dstr + "-")]
        kv_set(conn, "outing_consumed_day", dstr)
        kv_set(conn, "outing_consumed_count", len(today_ids))
    return found
