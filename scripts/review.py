"""digest 组装与 apply 幂等容错执行（核心逻辑独立于薄 CLI 壳）。"""
import bisect
import hashlib
import json
from pathlib import Path

import cadence
import mainlane
import mood
from applylane import norm_contract as _norm_contract, process_adds, weekly_block
from board import (add_note, cleanup_expired, close_row, contract_max,
                   interests_list, kv_float, kv_get, kv_json, kv_set, log_event,
                   parse_time_spec, recent_notes, to_iso)
from gates import daily_counts, held_reason, is_charged, is_night, item_due, open_outing_window, send_block
from intake import fetch_messages, find_cron_fires, owner_messages_between

WHY_CHOICES = ("care", "utility", "curiosity", "share")
DEFAULT_SALT = "hermes-autonomy-default-salt"
NOTES_LEGEND = ("notes 两档：fact 短期事实（默认字符串或 {\"text\":\"...\",\"kind\":\"fact\"}）带日期记，14 天后自动不再提示；"
                "pref 长期偏好仅在主人原话明确说“以后/以后都/每次都/永远/一直”时用 {\"text\":\"...\",\"kind\":\"pref\"} 记，"
                "30 天后自动失效、需再次明确才续期；一次性“今天不用/这次别问”不写 notes。")


def build_digest(conn, settings, now: float, hours=None) -> dict:
    try:
        mainlane.reconcile_pending(conn, settings, now)
    except Exception:
        pass
    cleanup_expired(conn, now)
    conn.commit()
    budget = cadence.budget_state(conn, settings, now)
    active = conn.execute("SELECT * FROM followups WHERE status='active' ORDER BY id").fetchall()
    gate_ok, _ = cadence.charge_gate(conn, settings, now)
    if not gate_ok:
        due_charged = [r for r in active if item_due(r, now) and is_charged(r)]
        if due_charged:
            cadence.defer_due_charged(conn, settings, now, due_charged, budget)
            conn.commit()
            active = conn.execute("SELECT * FROM followups WHERE status='active' ORDER BY id").fetchall()
    wm = kv_float(conn, "watermark", now - 6 * 3600)
    msgs, next_wm = fetch_messages(settings, wm, now, hours=hours)
    blocked, g_reason = send_block(conn, settings, now)
    cd_sec = float(settings.get("cooldown_minutes") or 0) * 60
    last_send = gates_last_send(conn)
    cooling = bool(last_send and now - last_send < cd_sec)
    dcount = daily_counts(conn, settings, now)
    dcount["charged_used"] = budget["used"]
    share_used = dcount["share_sent_today"]

    last_sent_map = {r["id"]: (r["last_sent_at"] or r["sent_at"]) for r in active if (r["last_sent_at"] or r["sent_at"])}
    replies_pool = []
    if last_sent_map:
        replies_pool = owner_messages_between(settings, min(last_sent_map.values()) - 1, now, limit=1000000)
    items, offered_due, offered_rev = [], [], {}
    for r in active:
        due = item_due(r, now)
        held, hreason = held_reason(due, r["why"], g_reason, settings, share_used)
        ls = last_sent_map.get(r["id"])
        reps = [{"t": m["t"], "src": m["src"], "text": m["text"]} for m in replies_pool if ls and m["ts"] > ls][-5:] if ls else []
        c = _norm_contract(r["why"], r["contract"])
        items.append({
            "id": r["id"], "key": r["key"], "why": r["why"], "contract": c,
            "origin": r["origin"] or "chat", "share_kind": r["share_kind"],
            "subject": r["subject"], "quote": r["quote"], "hint": r["hint"], "source": r["source"] or "chat",
            "revisit_at": to_iso(r["revisit_at"], settings), "due": due, "held": held, "held_reason": hreason,
            "expires_at": to_iso(r["expires_at"], settings), "sends": r["sends"] or 0, "max_sends": contract_max(r["why"], c),
            "last_sent_at": to_iso(ls, settings), "sent_text": (r["sent_text"] or "")[:300], "replies_since": reps,
        })
        if due:
            offered_due.append(r["id"])
            offered_rev[str(r["id"])] = r["revisit_at"]

    raw_fires = find_cron_fires(conn, settings, now) if settings.get("reminder_echo", True) else []
    fire_json = [{"fire_id": c["fire_id"], "job_id": c.get("job_id"), "job_name": c["job_name"],
                  "delivered_at": to_iso(c["delivered_at"], settings), "text": c["text"]} for c in raw_fires]

    mts = []
    if settings.get("mood"):
        try:
            mts = sorted(float(m["ts"]) for m in owner_messages_between(settings, now - 24 * 3600 - 1, now, limit=1000000))
        except Exception:
            mts = []

    def _replied(s, e):
        i = bisect.bisect_right(mts, s)
        return i < len(mts) and mts[i] <= e
    mview = mood.evaluate(conn, settings, now, replied_fn=_replied)
    wid = open_outing_window(conn, settings, now, consume=True)
    outing = None
    if wid:
        outing = {"go": True, "window_id": wid}
        ints = interests_list(settings)
        if ints:
            salt = settings.get("outing_salt") or DEFAULT_SALT
            idx = int(hashlib.sha256(f"{salt}:{wid}:focus".encode("utf-8")).hexdigest()[:8], 16) % len(ints)
            outing["focus"] = ints[idx]
        recent = [r[0] for r in conn.execute(
            "SELECT subject FROM followups WHERE why='share' AND (sent_at IS NOT NULL OR status='closed') "
            "AND subject IS NOT NULL ORDER BY COALESCE(sent_at, revisit_at, created_at) DESC, id DESC LIMIT 5").fetchall()]
        outing["recent"] = recent
        outing["weekly"] = weekly_block(conn, settings, now)
    pwid = cadence.open_ping_window(conn, settings, now, consume=True)
    ping = {"go": True, "window_id": pwid} if pwid else None

    due_count = sum(1 for x in items if x["due"])
    has_replies = any(x["replies_since"] for x in items)
    may_send = not blocked
    if may_send and (due_count > 0 or fire_json or outing or ping):
        mode = "review"
    elif msgs or has_replies:
        mode = "capture"
    else:
        mode = "quiet"

    kv_set(conn, "offered_watermark", repr(next_wm))
    kv_set(conn, "offered_due_ids", json.dumps(offered_due))
    kv_set(conn, "offered_due_rev", json.dumps(offered_rev))
    kv_set(conn, "offered_cron_fires", json.dumps([c["fire_id"] for c in raw_fires]))
    kv_set(conn, "offered_cron_map", json.dumps({c["fire_id"]: c["delivered_at"] for c in raw_fires}))
    kv_set(conn, "last_digest_at", repr(now))
    conn.commit()

    cli = f'python3 "{(Path(__file__).resolve().parent / "followups.py").as_posix()}"'
    usage = {
        "note": "命令直接照抄这里的完整字符串执行，禁止用 grep/sed/cat 查看插件源码查参数。text 参数填“要表达的要点/素材”（最终话术由主会话里的你本人组织）；执行命令只能用名为 terminal 的工具（不存在 shell 工具，禁止调用 shell）。非正事主动开口每天最多 2 条且两次间隔≥90 分钟，系统会硬拦截；非正事未来排期会加 0~45 分钟确定性抖动（now 立即到期除外）；预算可以不用完/0 条，正事（utility/系统提醒回音）照发。",
        "send_example": f'{cli} send --ids 80 --next 4h --text "问他维生素吃了没，每天 1 粒；语气随口一问别催"',
        "ping_example": f'{cli} send --ping --text "好久没聊了，随口问问最近在忙啥"（仅 digest.ping.go 时可用，可选）',
        "apply_example": f"echo '{{\"decisions\":[{{\"id\":12,\"action\":\"close\",\"outcome\":\"accepted\"}}],\"add\":[],\"notes\":[]}}' | {cli} apply",
        "apply_template": {
            "decisions": [{"id": 0, "action": "close(已回复闭环)|silent(暂不发改时间)|update(仅修正分类或时间)", "outcome": "accepted", "next": "no|30m|1h|4h|8h|1d", "contract": "echo 或 notice（仅在需要修正条目分类时填）", "why": "care/utility/curiosity/share（可选，需改分类时填）"}],
            "add": [{"why": "care|utility|curiosity|share", "contract": "echo|notice", "subject": "简短标题", "quote": "原话可选", "hint": "怎么提", "revisit_at": "now|1h|4h|+1d|+2d", "fire_id": "仅来自cron_fires时填", "origin": "outing|chat（可选，出门见闻填 outing）", "share_kind": "repo|video|news|other（可选，share 时填）"}],
            "notes": ["可选一条短期事实（带日期）", {"text": "可选长期偏好，仅当主人原话明确说以后都…时填", "kind": "pref"}],
        },
        "silence_example": f'{cli} silence --for 4h --reason "他说别发了"',
    }
    if mode == "quiet":
        usage["quiet_hint"] = "当前无事可办，直接回复 [SILENT]，不要调用任何工具"
    sview = {k: settings.get(k) for k in ("deliver_via", "dm_target", "multi_channel", "reminder_echo", "mood",
                                          "outing", "share_daily_max", "cooldown_minutes", "quiet_hours",
                                          "daily_chat_max", "chat_ping")}
    chat_budget = dict(budget)
    chat_budget["note"] = cadence.CHAT_BUDGET_NOTE
    return {
        "now": to_iso(now, settings), "watermark": to_iso(wm, settings), "next_watermark": to_iso(next_wm, settings),
        "mode": mode, "may_send": may_send, "hold_all_reason": g_reason, "night": is_night(settings, now),
        "cooling": cooling, "settings_view": sview, "usage": usage, "new_messages": len(msgs), "messages": msgs,
        "cron_fires": fire_json, "followups": items, "due_count": due_count, "mood": mview, "outing": outing,
        "ping": ping, "chat_budget": chat_budget, "notes": recent_notes(conn, 12, settings, now),
        "notes_legend": NOTES_LEGEND, "daily": dcount,
    }


def gates_last_send(conn) -> float:
    return kv_float(conn, "last_send", 0.0)


def apply_payload(conn, settings, data: dict, now: float) -> dict:
    closed, updated, auto_snoozed = [], [], []
    skipped, mentioned = [], set()
    cmap = kv_json(conn, "offered_cron_map", {}) or {}
    added, existing, evicted = process_adds(conn, settings, data.get("add", []), now, skipped)

    decisions = data.get("decisions", [])
    if not isinstance(decisions, list):
        skipped.append({"where": "decisions", "error": "decisions must be a list"})
        decisions = []
    for i, d in enumerate(decisions):
        if not isinstance(d, dict):
            skipped.append({"where": "decisions", "index": i, "error": "not an object"})
            continue
        try:
            fid = int(d.get("id"))
        except (TypeError, ValueError):
            skipped.append({"where": "decisions", "index": i, "error": "invalid id"})
            continue
        r = conn.execute("SELECT * FROM followups WHERE id=?", (fid,)).fetchone()
        if r is None:
            skipped.append({"id": fid, "error": "id not found"})
            continue
        action = str(d.get("action") or "silent").lower()
        nxt = d.get("next")
        is_no = isinstance(nxt, str) and nxt.strip().lower() == "no"
        if action == "close" or is_no:
            mentioned.add(fid)
            outc = str(d.get("outcome") or ("closed_no" if is_no and action != "close" else "closed"))
            if action == "close" and outc == "already_covered" and str(r["sent_msg_id"] or "").startswith("botchat:"):
                reason = "already delivered via bot_chat; close with accepted when user replies or silent to reschedule"
                skipped.append({"id": fid, "reason": reason, "error": reason})
                continue
            if close_row(conn, fid, outc):
                closed.append(fid)
                log_event(conn, "close", {"id": fid, "outcome": outc}, now)
        elif action in ("silent", "update", "send"):
            if r["status"] != "active":
                skipped.append({"id": fid, "error": f"item already {r['status']}"})
                continue
            mentioned.add(fid)
            new_why, new_c = r["why"], r["contract"]
            w_in = d.get("why")
            if isinstance(w_in, str) and w_in.strip() in WHY_CHOICES:
                new_why = w_in.strip()
            c_in = d.get("contract")
            if isinstance(c_in, str) and c_in.strip() in ("echo", "notice"):
                new_c = c_in.strip()
            if new_why == "share":
                new_c = "notice"
            default_sec = 4 * 3600 if new_c == "echo" else 8 * 3600
            if "next" in d or action == "silent":
                nxt_val = nxt if "next" in d else "4h"
                ts = parse_time_spec(nxt_val, now, default_sec, settings) or (now + default_sec)
                if not (new_why == "utility" or (r["origin"] or "chat") == "cron") and ts > now + 60:
                    ts = cadence.apply_jitter(ts, fid, settings, now)
                conn.execute("UPDATE followups SET revisit_at=?, why=?, contract=? WHERE id=?", (ts, new_why, new_c, fid))
            else:
                conn.execute("UPDATE followups SET why=?, contract=? WHERE id=?", (new_why, new_c, fid))
            if fid not in updated:
                updated.append(fid)
        else:
            skipped.append({"id": fid, "error": f"unknown action {action}"})

    for fid in kv_json(conn, "offered_due_ids", []) or []:
        try:
            fid = int(fid)
        except (TypeError, ValueError):
            continue
        if fid in mentioned:
            continue
        r = conn.execute("SELECT revisit_at, status FROM followups WHERE id=?", (fid,)).fetchone()
        orig = (kv_json(conn, "offered_due_rev", {}) or {}).get(str(fid))
        if r and r["status"] == "active" and orig is not None and r["revisit_at"] == orig:
            conn.execute("UPDATE followups SET revisit_at=? WHERE id=?", (now + 4 * 3600, fid))
            auto_snoozed.append(fid)
    if auto_snoozed:
        log_event(conn, "auto_snooze", {"ids": auto_snoozed, "revisit_at": now + 4 * 3600}, now)
    kv_set(conn, "offered_due_ids", "[]")
    kv_set(conn, "offered_due_rev", "{}")

    ow = kv_get(conn, "offered_watermark")
    if ow:
        kv_set(conn, "watermark", ow)
    for fire_id in kv_json(conn, "offered_cron_fires", []) or []:
        conn.execute("INSERT OR IGNORE INTO seen_fires (fire_id, seen_at) VALUES (?,?)", (str(fire_id), now))
    kv_set(conn, "offered_cron_fires", "[]")
    kv_set(conn, "offered_cron_map", "{}")
    kv_set(conn, "last_apply_at", repr(now))

    n_notes = 0
    notes = data.get("notes")
    if notes is not None and not isinstance(notes, list):
        skipped.append({"where": "notes", "error": "notes must be a list"})
    if isinstance(notes, list):
        for j, t in enumerate(notes[:3]):
            if isinstance(t, str):
                text, kind = t, "fact"
            elif isinstance(t, dict):
                text, kind = t.get("text"), t.get("kind", "fact")
            else:
                text, kind = None, "fact"
            if isinstance(text, str) and text.strip():
                n_notes += 1 if add_note(conn, text, now, kind=kind) else 0
            else:
                skipped.append({"where": "notes", "index": j, "error": "note must be non-empty str or {text, kind}"})
    log_event(conn, "apply", {"added": added, "closed": closed, "updated": updated,
                              "skipped": len(skipped), "evicted": evicted}, now)
    conn.commit()
    return {"ok": True, "applied": {"added": added, "existing": existing, "closed": closed, "updated": updated,
                                     "notes": n_notes, "auto_snoozed": auto_snoozed, "evicted": evicted},
            "skipped": skipped}
