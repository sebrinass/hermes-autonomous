"""主动消息投递：默认经主会话 Bot Chat（deliver_botchat 桥），保留显式 push 回退。"""
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

from board import (contract_max, deliver_via, delivery_timeout, kv_get, kv_json,
                   kv_set, log_event, parse_time_spec)
from gates import daily_counts, send_block
import mainlane

SEND_TIMEOUT = 45


def hermes_command() -> list:
    env_bin = (os.environ.get("AUTONOMY_HERMES_BIN") or "").strip()
    candidates = [env_bin, shutil.which("hermes"), str(Path.home() / ".local" / "bin" / "hermes")]
    b = next((c for c in candidates if c and (os.path.isfile(c) or shutil.which(c))), "hermes")
    low = b.lower()
    if low.endswith(".py"):
        return [sys.executable, b]
    if low.endswith((".cmd", ".bat")):
        return ["cmd", "/c", b]
    return [b]


def _last_doc(out: str):
    dec = json.JSONDecoder()
    pos = out.rfind("{")
    fallback = None
    while pos >= 0:
        try:
            doc, _ = dec.raw_decode(out[pos:])
            if isinstance(doc, dict):
                if any(k in doc for k in ("success", "message_id", "error")):
                    return doc
                if fallback is None:
                    fallback = doc
        except Exception:
            pass
        pos = out.rfind("{", 0, pos)
    return fallback


def _record_error(conn, ids, error, now, commit=True):
    conn.execute("INSERT INTO send_errors (ts, ids, error) VALUES (?,?,?)", (now, ",".join(map(str, ids)), str(error)[:1000]))
    if commit:
        conn.commit()


def _mark_cron_fires_seen(conn, rows, now) -> None:
    marked = set()
    for r in rows.values():
        ref = r["source_ref"] or ""
        if ref.startswith("cronfire:") and ref[len("cronfire:"):]:
            fid = ref[len("cronfire:"):]
            marked.add(fid)
            conn.execute("INSERT OR IGNORE INTO seen_fires (fire_id, seen_at) VALUES (?,?)", (fid, now))
    if marked:
        offered = kv_json(conn, "offered_cron_fires", []) or []
        if isinstance(offered, list) and offered:
            kv_set(conn, "offered_cron_fires", json.dumps([x for x in offered if x not in marked], ensure_ascii=False))


def _mood_view_safe(conn, settings, now):
    if not settings.get("mood"):
        return None
    try:
        from mood import load as mood_load, view as mood_view
        return mood_view(mood_load(conn, now))
    except Exception:
        return None


def _send_bot_chat(conn, settings, ids, rows, body, next_arg, now) -> dict:
    timeout_s = delivery_timeout(settings)
    delivery_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"ha-mainlane|{sorted(ids)}|{body.strip()}|{int(now // 60)}"))
    recent = conn.execute("SELECT detail FROM events WHERE kind='send' AND ts>=? AND ts<=?",
                          (now - 60, now + 5)).fetchall()
    for e in recent:
        try:
            if json.loads(e["detail"] or "{}").get("delivery_id") == delivery_id:
                return {"ok": True, "duplicate": True, "ids": ids, "via": "bot_chat", "delivery_id": delivery_id}
        except Exception:
            pass

    mview = _mood_view_safe(conn, settings, now)
    notice_message = mainlane.compose_notice(list(rows.values()), body, mview,
                                             owner_name=str(settings.get("owner_name") or "主人"))
    res = mainlane.deliver_to_main(notice_message, delivery_id, timeout_s=timeout_s)
    mid = f"botchat:{delivery_id}"

    if res.get("ok") and res.get("settled") and res.get("reply"):
        reply = res["reply"]
        closed, sched, sends_map, whys = [], {}, {}, []
        for fid in ids:
            r = rows[fid]
            why, contract = r["why"], r["contract"]
            whys.append(why)
            ns = int(r["sends"] or 0) + 1
            sends_map[str(fid)] = ns
            cmax = contract_max(why, contract)
            if (why == "share" or contract == "notice") and ns >= cmax:
                conn.execute("UPDATE followups SET status='closed', outcome='sent_once', sends=?, sent_at=?, last_sent_at=?, sent_msg_id=?, sent_text=? WHERE id=?",
                             (ns, now, now, mid, reply[:1200], fid))
                closed.append(fid)
                continue
            if contract == "echo":
                if isinstance(next_arg, str) and next_arg.strip().lower() == "no":
                    outc = "done"
                elif ns >= cmax:
                    outc = "max_checks"
                else:
                    ts = parse_time_spec(next_arg if next_arg is not None else "+4h", now, 4 * 3600, settings)
                    if ts is None or ts <= now:
                        ts = now + 3600
                    conn.execute("UPDATE followups SET revisit_at=?, sends=?, sent_at=?, last_sent_at=?, sent_msg_id=?, sent_text=? WHERE id=?",
                                 (ts, ns, now, now, mid, reply[:1200], fid))
                    sched[str(fid)] = ts
                    continue
                conn.execute("UPDATE followups SET status='closed', outcome=?, sends=?, sent_at=?, last_sent_at=?, sent_msg_id=?, sent_text=? WHERE id=?",
                             (outc, ns, now, now, mid, reply[:1200], fid))
            else:
                conn.execute("UPDATE followups SET status='closed', outcome='done', sends=?, sent_at=?, last_sent_at=?, sent_msg_id=?, sent_text=? WHERE id=?",
                             (ns, now, now, mid, reply[:1200], fid))
            closed.append(fid)
        kv_set(conn, "last_send", repr(now))
        log_event(conn, "send", {"ids": ids, "whys": whys, "text": reply[:1200], "intent": body[:600],
                                 "via": "bot_chat", "delivery_id": delivery_id, "message_id": mid}, now)
        _mark_cron_fires_seen(conn, rows, now)
        conn.commit()
        return {"ok": True, "ids": ids, "via": "bot_chat", "settled": True, "delivery_id": delivery_id,
                "message_id": mid, "sends": sends_map, "closed": closed, "scheduled": sched,
                "main_reply": reply[:300]}

    if res.get("admitted") and not res.get("settled"):
        for fid in ids:
            r = rows[fid]
            ns = int(r["sends"] or 0) + 1
            rev = now + 2 * 3600
            if r["contract"] == "echo" and next_arg is not None and not (isinstance(next_arg, str) and next_arg.strip().lower() == "no"):
                ts = parse_time_spec(next_arg, now, 2 * 3600, settings)
                if ts and ts > now:
                    rev = ts
            conn.execute("UPDATE followups SET revisit_at=?, sends=?, sent_at=?, last_sent_at=?, sent_msg_id=?, sent_text=? WHERE id=?",
                         (rev, ns, now, now, mid, "（已递主会话，排队中）", fid))
        pending = kv_json(conn, "pending_receipts", {}) or {}
        if not isinstance(pending, dict):
            pending = {}
        pending[delivery_id] = {"ids": ids, "ts": now, "state": "pending", "next_arg": next_arg, "counted": True}
        kv_set(conn, "pending_receipts", json.dumps(pending, ensure_ascii=False))
        kv_set(conn, "last_send", repr(now))
        log_event(conn, "send", {"ids": ids, "whys": [rows[i]["why"] for i in ids], "text": body[:600],
                                 "intent": body[:600], "queued_only": True, "via": "bot_chat",
                                 "delivery_id": delivery_id, "message_id": mid}, now)
        _mark_cron_fires_seen(conn, rows, now)
        conn.commit()
        return {"ok": True, "queued": True, "settled": False, "delivery_id": delivery_id, "ids": ids,
                "note": "已持久化递入主会话队列，主会话空闲后自动开口"}

    # 分支 C：失败或主会话决定 [SILENT] —— 不加 sends、不更新 last_send
    if res.get("settled"):
        for fid in ids:
            conn.execute("UPDATE followups SET revisit_at=? WHERE id=? AND status='active'", (now + 3600, fid))
        _record_error(conn, ids, "main_silent: settled without valid reply", now, commit=False)
        conn.commit()
        return {"ok": False, "refused": "main_silent", "error": "main chat chose [SILENT], deferred 1h",
                "ids": ids, "delivery_id": delivery_id}
    if res.get("ambiguous"):
        # 网络/桥异常但可能已到达对端：不加 sends、不动 last_send，顺延 30 分钟观察并登记 pending 对账
        for fid in ids:
            conn.execute("UPDATE followups SET revisit_at=? WHERE id=? AND status='active'", (now + 1800, fid))
        err = res.get("error") or "bot_chat deliver uncertain"
        _record_error(conn, ids, f"ambiguous_deliver: {err}", now, commit=False)
        pending = kv_json(conn, "pending_receipts", {}) or {}
        if not isinstance(pending, dict):
            pending = {}
        pending[delivery_id] = {"ids": ids, "ts": now, "state": "pending", "next_arg": next_arg, "counted": False}
        kv_set(conn, "pending_receipts", json.dumps(pending, ensure_ascii=False))
        log_event(conn, "send_ambiguous", {"delivery_id": delivery_id, "ids": ids, "error": str(err)[:300]}, now)
        conn.commit()
        return {"ok": False, "ambiguous": True, "error": f"ambiguous_deliver: {str(err)[:280]}",
                "ids": ids, "delivery_id": delivery_id}
    err = res.get("error") or f"bot_chat deliver failed: {res.get('status')}"
    _record_error(conn, ids, err, now, commit=True)
    return {"ok": False, "error": str(err)[:300], "ids": ids, "delivery_id": delivery_id}


def _send_push(conn, settings, ids, rows, body, next_arg, now) -> dict:
    target = str(settings.get("dm_target") or "").strip()
    hcmd = hermes_command()
    args = ["send", "--to", target, "--json", "--file", "-"]
    try:
        try:
            p = subprocess.run(hcmd + args, input=body, capture_output=True, text=True, encoding="utf-8", timeout=SEND_TIMEOUT)
        except OSError:
            p = subprocess.run([sys.executable, hcmd[0]] + args, input=body, capture_output=True, text=True, encoding="utf-8", timeout=SEND_TIMEOUT)
    except Exception as e:
        _record_error(conn, ids, f"spawn failed: {e}", now)
        return {"ok": False, "error": f"hermes spawn failed: {e}", "ids": ids}
    doc = _last_doc(p.stdout or "")
    ok_doc = (p.returncode == 0 and isinstance(doc, dict) and doc.get("success") is True
              and not doc.get("error") and not doc.get("skipped"))
    mid = str((doc or {}).get("message_id") or "").strip() if ok_doc else ""
    if ok_doc and not mid and target.split(":", 1)[0].strip().lower() == "push":
        mid = f"push-{int(now * 1000)}-{uuid.uuid4().hex[:8]}"
    if not ok_doc or not mid:
        err = (doc or {}).get("error") or (doc or {}).get("reason") or (p.stderr or "").strip() or (p.stdout or "").strip() or f"exit {p.returncode}"
        _record_error(conn, ids, str(err), now)
        return {"ok": False, "error": f"send failed: {str(err)[:300]}", "ids": ids}

    closed, sched, sends_map = [], {}, {}
    whys = []
    for fid in ids:
        r = rows[fid]
        why, contract = r["why"], r["contract"]
        whys.append(why)
        ns = int(r["sends"] or 0) + 1
        sends_map[str(fid)] = ns
        if why == "share" or contract == "notice":
            if ns >= contract_max(why, contract):
                conn.execute("UPDATE followups SET status='closed', outcome='sent_once', sends=?, sent_at=?, last_sent_at=?, sent_msg_id=?, sent_text=? WHERE id=?",
                             (ns, now, now, mid, body[:1200], fid))
                closed.append(fid)
                continue
        if contract == "echo":
            if isinstance(next_arg, str) and next_arg.strip().lower() == "no":
                outc = "done"
            elif ns >= 2:
                outc = "max_checks"
            else:
                ts = parse_time_spec(next_arg if next_arg is not None else "+4h", now, 4 * 3600, settings)
                if ts is None or ts <= now:
                    ts = now + 3600
                conn.execute("UPDATE followups SET revisit_at=?, sends=?, sent_at=?, last_sent_at=?, sent_msg_id=?, sent_text=? WHERE id=?",
                             (ts, ns, now, now, mid, body[:1200], fid))
                sched[str(fid)] = ts
                continue
        else:
            outc = "done"
        conn.execute("UPDATE followups SET status='closed', outcome=?, sends=?, sent_at=?, last_sent_at=?, sent_msg_id=?, sent_text=? WHERE id=?",
                     (outc, ns, now, now, mid, body[:1200], fid))
        closed.append(fid)
    kv_set(conn, "last_send", repr(now))
    log_event(conn, "send", {"ids": ids, "whys": whys, "text": body[:1200], "target": target, "message_id": mid}, now)
    conn.commit()
    return {"ok": True, "ids": ids, "target": target, "message_id": mid, "sends": sends_map, "closed": closed, "scheduled": sched}


def send_items(conn, settings, raw_ids, text, next_arg=None, now=None) -> dict:
    from board import now_ts
    now = now_ts() if now is None else float(now)
    raw_list = raw_ids.split(",") if isinstance(raw_ids, str) else ([raw_ids] if isinstance(raw_ids, int) else (raw_ids or []))
    try:
        ids = list(dict.fromkeys(int(x) for x in raw_list if str(x).strip() != ""))
    except (TypeError, ValueError):
        return {"ok": False, "error": "invalid ids"}
    body = (text or "").strip()
    if not ids or not body:
        return {"ok": False, "error": "ids and non-empty text are required"}
    blocked, reason = send_block(conn, settings, now)
    if blocked:
        return {"ok": False, "refused": reason, "error": f"blocked by gate: {reason}", "ids": ids}
    rows = {}
    for fid in ids:
        r = conn.execute("SELECT * FROM followups WHERE id=?", (fid,)).fetchone()
        if r is None or r["status"] != "active":
            return {"ok": False, "refused": "not_active", "error": f"item {fid} is not active", "ids": ids}
        if (r["sends"] or 0) >= contract_max(r["why"], r["contract"]):
            return {"ok": False, "refused": "cap", "error": f"item {fid} reached max sends", "ids": ids}
        rows[fid] = r
    max_share = int(settings.get("share_daily_max") or 0)
    n_share = sum(1 for r in rows.values() if r["why"] == "share")
    if n_share and daily_counts(conn, settings, now)["share_sent_today"] + n_share > max_share:
        return {"ok": False, "refused": "share_daily_cap", "error": "share daily cap reached", "ids": ids}

    if deliver_via(settings) == "push":
        return _send_push(conn, settings, ids, rows, body, next_arg, now)
    return _send_bot_chat(conn, settings, ids, rows, body, next_arg, now)
