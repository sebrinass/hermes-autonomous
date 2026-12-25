"""digest 组装与 apply 幂等容错执行（核心逻辑独立于薄 CLI 壳）。"""
import json
from pathlib import Path

from board import (add_note, calc_expires, cleanup_expired, close_row, contract_max,
                   insert_followup, kv_float, kv_get, kv_json, kv_set, log_event,
                   parse_time_spec, recent_notes, to_iso)
from gates import daily_counts, held_reason, is_night, item_due, open_outing_window, send_block
from intake import fetch_messages, find_cron_fires, fire_delivered_at, owner_messages_between
from mood import apply_changes, load as mood_load, advance as mood_advance, view as mood_view
import mainlane

WHY_CHOICES = ("care", "utility", "curiosity", "share")


def _norm_contract(why, c):
    if why == "share":
        return "notice"
    if c in ("notice", "echo"):
        return c
    return "echo" if c in ("reminder", "care") else "notice"


def build_digest(conn, settings, now: float, hours=None) -> dict:
    try:
        mainlane.reconcile_pending(conn, settings, now)
    except Exception:
        pass
    cleanup_expired(conn, now)
    conn.commit()
    wm = kv_float(conn, "watermark", now - 6 * 3600)
    msgs, next_wm = fetch_messages(settings, wm, now, hours=hours)
    blocked, g_reason = send_block(conn, settings, now)
    cd_sec = float(settings.get("cooldown_minutes") or 0) * 60
    cooling = bool(gates_last_send(conn) and now - gates_last_send(conn) < cd_sec)
    dcount = daily_counts(conn, settings, now)
    share_used, share_max = dcount["share_sent_today"], int(settings.get("share_daily_max") or 0)

    active = conn.execute("SELECT * FROM followups WHERE status='active' ORDER BY id").fetchall()
    last_sent_map = {r["id"]: (r["last_sent_at"] or r["sent_at"]) for r in active if (r["last_sent_at"] or r["sent_at"])}
    replies_pool = []
    if last_sent_map:
        pool_all = owner_messages_between(settings, min(last_sent_map.values()) - 1, now, limit=1000000)
        replies_pool = pool_all
    items, offered_due, offered_rev = [], [], {}
    for r in active:
        due = item_due(r, now)
        held, hreason = held_reason(due, r["why"], g_reason, settings, share_used)
        ls = last_sent_map.get(r["id"])
        reps = [{"t": m["t"], "src": m["src"], "text": m["text"]} for m in replies_pool if ls and m["ts"] > ls][-5:] if ls else []
        c = _norm_contract(r["why"], r["contract"])
        items.append({
            "id": r["id"], "key": r["key"], "why": r["why"], "contract": c,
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

    mstate = mood_advance(mood_load(conn, now), now) if settings.get("mood") else None
    mview = mood_view(mstate) if mstate is not None else None
    wid = open_outing_window(conn, settings, now, consume=True)
    outing = None
    if wid:
        outing = {"go": True, "window_id": wid}
        if mview:
            outing["interest_band"], outing["mood_band"] = mview["interest_band"], mview["band"]

    due_count = sum(1 for x in items if x["due"])
    has_replies = any(x["replies_since"] for x in items)
    may_send = not blocked
    if may_send and (due_count > 0 or fire_json or outing):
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
        "note": "命令直接照抄这里的完整字符串执行，禁止用 grep/sed/cat 查看插件源码查参数。text 参数填“要表达的要点/素材”（最终话术由主会话里的你本人组织）；执行命令只能用名为 terminal 的工具（不存在 shell 工具，禁止调用 shell）。",
        "send_example": f'{cli} send --ids 80 --next 4h --text "问他维生素吃了没，每天 1 粒；语气随口一问别催"',
        "apply_example": f"echo '{{\"decisions\":[{{\"id\":12,\"action\":\"close\",\"outcome\":\"accepted\"}}],\"add\":[],\"notes\":[]}}' | {cli} apply",
        "apply_template": {
            "decisions": [{"id": 0, "action": "close(已回复闭环)|silent(暂不发改时间)|update(仅修正分类或时间)", "outcome": "accepted", "next": "no|30m|1h|4h|8h|1d", "contract": "echo 或 notice（仅在需要修正条目分类时填）", "why": "care/utility/curiosity/share（可选，需改分类时填）"}],
            "add": [{"why": "care|utility|curiosity|share", "contract": "echo|notice", "subject": "简短标题", "quote": "原话可选", "hint": "怎么提", "revisit_at": "now|1h|4h|+1d|+2d", "fire_id": "仅来自cron_fires时填"}],
            "notes": ["可选一句话"],
            "mood": [{"code": "happy|fun|annoyed|frustration|bored"}],
        },
        "silence_example": f'{cli} silence --for 4h --reason "他说别发了"',
    }
    if mode == "quiet":
        usage["quiet_hint"] = "当前无事可办，直接回复 [SILENT]，不要调用任何工具"
    sview = {k: settings.get(k) for k in ("deliver_via", "dm_target", "multi_channel", "reminder_echo", "mood", "outing", "share_daily_max", "cooldown_minutes", "quiet_hours")}
    return {
        "now": to_iso(now, settings), "watermark": to_iso(wm, settings), "next_watermark": to_iso(next_wm, settings),
        "mode": mode, "may_send": may_send, "hold_all_reason": g_reason, "night": is_night(settings, now),
        "cooling": cooling, "settings_view": sview, "usage": usage, "new_messages": len(msgs), "messages": msgs,
        "cron_fires": fire_json, "followups": items, "due_count": due_count, "mood": mview, "outing": outing,
        "notes": recent_notes(conn, 12, settings), "daily": dcount,
    }


def gates_last_send(conn) -> float:
    return kv_float(conn, "last_send", 0.0)


def apply_payload(conn, settings, data: dict, now: float) -> dict:
    added, existing, closed, updated, auto_snoozed = [], [], [], [], []
    skipped, mentioned = [], set()
    annoyed_new = 0
    cmap = kv_json(conn, "offered_cron_map", {}) or {}

    adds = data.get("add", [])
    if not isinstance(adds, list):
        skipped.append({"where": "add", "error": "add must be a list"})
        adds = []
    for i, raw in enumerate(adds[:200]):
        try:
            if not isinstance(raw, dict):
                raise ValueError("add item must be object")
            subject = str(raw.get("subject") or "").strip()
            if not subject:
                raise ValueError("missing subject")
            fire_id = str(raw.get("fire_id") or "").strip() or None
            why = str(raw.get("why") or ("care" if (raw.get("contract") == "echo" or fire_id) else "curiosity"))
            contract = "echo" if fire_id else _norm_contract(why, raw.get("contract"))
            if why == "share":
                contract = "notice"
            source_ref = f"cronfire:{fire_id}" if fire_id else (str(raw.get("source_ref")) if raw.get("source_ref") else None)
            if source_ref:
                r = conn.execute("SELECT id FROM followups WHERE source_ref=? ORDER BY id LIMIT 1", (source_ref,)).fetchone()
                if r:
                    existing.append(r[0])
                    continue
            if raw.get("key"):
                r = conn.execute("SELECT id FROM followups WHERE key=? AND status='active'", (str(raw["key"]),)).fetchone()
                if r:
                    existing.append(r[0])
                    continue
            rev_arg = raw.get("next") or raw.get("revisit_at")
            if fire_id:
                revisit = parse_time_spec(rev_arg if rev_arg not in (None, "") else "+1h", now, 3600, settings)
            elif rev_arg not in (None, ""):
                revisit = parse_time_spec(rev_arg, now, 4 * 3600 if contract == "echo" else 8 * 3600, settings)
            else:
                revisit = now if contract == "notice" else now + 3600
            if revisit is None:
                revisit = now + 3600
            fire_ts = cmap.get(fire_id) if fire_id else None
            if fire_id and fire_ts is None:
                fire_ts = fire_delivered_at(fire_id)
            if fire_ts is None and fire_id and isinstance(raw.get("sent_at"), (int, float)) and not isinstance(raw.get("sent_at"), bool):
                fire_ts = float(raw["sent_at"])
            sent_init = (float(fire_ts) if fire_ts else now) if fire_id else None
            row = {
                "key": str(raw["key"]) if raw.get("key") else None, "why": why, "contract": contract,
                "subject": subject, "quote": str(raw.get("quote") or "")[:2000], "hint": str(raw.get("hint") or "")[:1000],
                "revisit_at": revisit, "expires_at": calc_expires(raw.get("expires_at"), why, revisit, now, settings),
                "sends": 1 if sent_init else 0, "sent_at": sent_init, "last_sent_at": sent_init,
                "source": str(raw.get("source") or ("cron" if fire_id else "chat")), "source_ref": source_ref,
            }
            nid = insert_followup(conn, row, now, settings)
            added.append(nid)
        except Exception as e:
            skipped.append({"where": "add", "index": i, "error": str(e)[:200]})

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
            if board_close(conn, fid, outc):
                closed.append(fid)
                if outc == "annoyed":
                    annoyed_new += 1
                log_event(conn, "close", {"id": fid, "outcome": outc}, now)
        elif action in ("silent", "update", "send"):
            if r["status"] != "active":
                skipped.append({"id": fid, "error": f"item already {r['status']}"})
                continue
            mentioned.add(fid)
            new_why = r["why"]
            new_c = r["contract"]
            w_in = d.get("why")
            if isinstance(w_in, str) and w_in.strip() in WHY_CHOICES:
                new_why = w_in.strip()
            c_in = d.get("contract")
            if isinstance(c_in, str) and c_in.strip() in ("echo", "notice"):
                new_c = c_in.strip()
            if new_why == "share":
                new_c = "notice"
            changed_meta = (new_why != r["why"] or new_c != r["contract"])
            default_sec = 4 * 3600 if new_c == "echo" else 8 * 3600
            if "next" in d or action == "silent" or not changed_meta:
                nxt_val = nxt if "next" in d else ("4h" if action == "silent" else None)
                ts = parse_time_spec(nxt_val, now, default_sec, settings) or (now + default_sec)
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
            if isinstance(t, str) and t.strip():
                n_notes += 1 if add_note(conn, t, now) else 0
            else:
                skipped.append({"where": "notes", "index": j, "error": "note must be non-empty str"})
    mood_in = data.get("mood")
    if mood_in is not None and not isinstance(mood_in, list):
        skipped.append({"where": "mood", "error": "mood must be a list"})
        mood_in = None
    if settings.get("mood"):
        apply_changes(conn, mood_in, annoyed_new, now)
    log_event(conn, "apply", {"added": added, "closed": closed, "updated": updated, "skipped": len(skipped)}, now)
    conn.commit()
    return {"ok": True, "applied": {"added": added, "existing": existing, "closed": closed, "updated": updated, "notes": n_notes, "auto_snoozed": auto_snoozed}, "skipped": skipped}


def board_close(conn, fid, outc) -> bool:
    return close_row(conn, fid, outc)
