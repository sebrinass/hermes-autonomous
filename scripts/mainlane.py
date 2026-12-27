"""主会话 Bot Chat 投递桥接、回执查询、notice 组装与排队回执对账。"""
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from board import contract_max, kv_json, kv_set, log_event, parse_time_spec  # noqa: E402

SCRIPT = Path(__file__).resolve().with_name("deliver_botchat.py")
RESULT_STATUSES = ("settled", "queued", "claimed", "canonical")
TERMINAL_FAIL = ("failed", "cancelled", "refused")


def is_admitted(receipt, message=None) -> bool:
    if not isinstance(receipt, dict) or receipt.get("refused") is True:
        return False
    st = receipt.get("status")
    if st in TERMINAL_FAIL:
        return False
    if message is not None and "message" in receipt and receipt["message"] != message:
        return False
    adm = receipt.get("admission_id")
    return bool((isinstance(adm, str) and adm.strip()) or adm) or st in RESULT_STATUSES


def extract_reply(receipt):
    if not isinstance(receipt, dict):
        return None
    r = receipt.get("reply")
    if isinstance(r, str) and r.strip() and r.strip() != "[SILENT]":
        return r.strip()
    return None


def profile_home() -> str:
    return os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")


def venv_python() -> str:
    env_py = (os.environ.get("AUTONOMY_HERMES_PYTHON") or "").strip()
    if env_py:
        return env_py
    cand = Path.home() / ".hermes" / "hermes-agent" / "venv" / "bin" / "python3"
    return str(cand) if cand.is_file() else sys.executable


def _last_json(out: str):
    dec, pos, fallback = json.JSONDecoder(), out.rfind("{"), None
    while pos >= 0:
        try:
            doc, _ = dec.raw_decode(out[pos:])
            if isinstance(doc, dict):
                if "ok" in doc or "receipt" in doc:
                    return doc
                if fallback is None:
                    fallback = doc
        except Exception:
            pass
        pos = out.rfind("{", 0, pos)
    return fallback


def _run(args, timeout_s, message=None):
    return subprocess.run([venv_python(), str(SCRIPT), "--home", profile_home()] + args,
                          input=message, capture_output=True, text=True, encoding="utf-8",
                          timeout=timeout_s, env=os.environ.copy())



def deliver_to_main(message, delivery_id, timeout_s=20) -> dict:
    try:
        ts = max(0.0, min(25.0, float(timeout_s)))
    except (TypeError, ValueError):
        ts = 20.0
    base = {"ok": False, "admitted": False, "delivery_id": delivery_id,
            "status": None, "reply": None, "settled": False, "error": None, "ambiguous": False}
    try:
        p = _run(["deliver", "--id", str(delivery_id), "--timeout", str(ts)], max(30.0, ts + 15), message)
    except Exception as e:
        base["error"] = f"subprocess: {type(e).__name__}: {e}"
        return base
    doc = _last_json(p.stdout or "")
    if not isinstance(doc, dict):
        base["error"] = ((p.stderr or p.stdout or f"exit {p.returncode}").strip()[:500])
        return base
    receipt = doc.get("receipt") if isinstance(doc.get("receipt"), dict) else {}
    st = receipt.get("status")
    reply = extract_reply(receipt)
    admitted = is_admitted(receipt, message) if receipt else bool(doc.get("admitted"))
    ok = bool(doc.get("ok")) and st not in TERMINAL_FAIL and receipt.get("refused") is not True
    err = None
    if not ok:
        err = doc.get("error") or receipt.get("error") or receipt.get("reason") or f"status={st}"
    return {"ok": ok, "admitted": admitted, "delivery_id": delivery_id, "status": st,
            "reply": reply, "settled": st == "settled" or receipt.get("settled") is True,
            "error": str(err)[:500] if err is not None else None,
            "ambiguous": bool(doc.get("ambiguous"))}


def query_deliveries(delivery_ids) -> dict:
    """单次子进程批量查询回执，返回 {delivery_id: receipt_or_None}；失败返回空 dict。"""
    ids = list(dict.fromkeys(str(x) for x in (delivery_ids or []) if str(x).strip()))
    if not ids:
        return {}
    args = ["query"]
    for did in ids:
        args += ["--id", did]
    try:
        p = _run(args, 20)
        doc = _last_json(p.stdout or "")
        if isinstance(doc, dict) and doc.get("ok"):
            rmap = doc.get("receipts")
            if isinstance(rmap, dict):
                return rmap
            if len(ids) == 1:
                r = doc.get("receipt")
                return {ids[0]: r if isinstance(r, dict) else None}
    except Exception:
        pass
    return {}


def query_delivery(delivery_id):
    r = query_deliveries([delivery_id]).get(delivery_id)
    return r if isinstance(r, dict) else None


def _mood_line(mood_view):
    mv = mood_view if isinstance(mood_view, dict) else None
    band = mv.get("band") if mv else (mood_view if isinstance(mood_view, str) else None)
    if band == "high":
        tip = (mv or {}).get("tone_hint") if mv else None
        return "（心情提示：" + (tip or "心情不错：语气松快一点、可以有精神些，但别浮夸。") + "）"
    if band == "low":
        tip = (mv or {}).get("tone_hint") if mv else None
        return "（心情提示：" + (tip or "有点蔫：句子短一点、平实一点，正事照样说清楚。") + "）"
    return None


def compose_notice(items_rows, intent_text, mood_view=None, owner_name="主人") -> str:
    subjects = []
    for r in items_rows or []:
        s = r["subject"] if hasattr(r, "__getitem__") else str(r)
        if s and s not in subjects:
            subjects.append(str(s))
        if len(subjects) >= 2:
            break
    subj_text = "；".join(subjects) or "后台留意的事"
    who = str(owner_name or "主人")
    lines = [
        f"[后台留意递话 · 这是系统内部消息，不是{who}发的]",
        f"用你自己的口吻，像平时聊天那样顺口跟{who}说 1~2 句（最多 3 句）。下面只是个念头和要点，不是让你念稿（别念稿）：用你自己的说法和态度，可以带点反应、吐槽或好奇，也可以反问一句；**别全倒：别把细节一口气全倒出来，{who}问了你再展开**；不要解释“后台/插件/纸条/系统”。",
        f"- 由头：{subj_text[:200]}",
        f"- 想说的点：{str(intent_text).strip()[:1200]}",
    ]
    mood_line = _mood_line(mood_view)
    if mood_line:
        lines.append(mood_line)
    lines.append(f"如果你们最近刚聊过、或此刻不合适，只回 [SILENT]；正常说完直接对{who}说，不要解释这条提示。")
    return "\n".join(lines)


def compose_ping(intent_text, mood_view=None, owner_name="主人") -> str:
    who = str(owner_name or "主人")
    lines = [
        f"[后台留意递话 · 纯闲聊，不是{who}发来的]",
        f"没有具体事情，就是好久没聊了，用你自己的口吻随口跟{who}搭句话（1~2 句，别硬找话题、别像打卡、别追问‘在干嘛’式查岗；可以是你自己刚想到/刚在忙的事、或者单纯想起来聊一句）；不要解释这条提示。",
        f"- 想说的点：{str(intent_text).strip()[:1200]}",
    ]
    mood_line = _mood_line(mood_view)
    if mood_line:
        lines.append(mood_line)
    lines.append("不想说就只回 [SILENT]。")
    return "\n".join(lines)


def _revert_items(conn, ids, now, silent=False) -> None:
    for fid in ids:
        r = conn.execute("SELECT status, sends, revisit_at FROM followups WHERE id=?", (fid,)).fetchone()
        if r and r["status"] == "active" and (r["sends"] or 0) > 0:
            rev = max(r["revisit_at"] or 0, now + 3600) if silent else now + 1800
            left = (r["sends"] or 0) - 1
            if left <= 0:
                conn.execute("UPDATE followups SET sends=0, revisit_at=?, sent_at=NULL, last_sent_at=NULL, "
                             "sent_msg_id=NULL, sent_text=NULL WHERE id=?", (rev, fid))
            else:
                conn.execute("UPDATE followups SET sends=?, revisit_at=? WHERE id=?", (left, rev, fid))


def _defer_items(conn, ids, now, seconds) -> None:
    """counted=False 时不加减 sends，只确保 revisit_at 不早于 now+seconds。"""
    for fid in ids:
        conn.execute("UPDATE followups SET revisit_at=MAX(COALESCE(revisit_at, 0), ?) WHERE id=? AND status='active'",
                     (now + seconds, fid))


def _apply_settled_reply(conn, r, rec, ts, did, reply, now, settings) -> None:
    fid = r["id"]
    counted = rec.get("counted", True) is not False
    ns = int(r["sends"] or 0) + (0 if counted else 1)
    nxt_arg = rec.get("next_arg")
    is_no = isinstance(nxt_arg, str) and nxt_arg.strip().lower() == "no"
    cmax = contract_max(r["why"], r["contract"])
    outc = None
    if r["why"] == "share" or r["contract"] == "notice":
        if ns >= cmax:
            outc = "sent_once"
    elif r["contract"] == "echo":
        if is_no:
            outc = "done"
        elif ns >= cmax:
            outc = "max_checks"
    if counted:
        if outc:
            conn.execute("UPDATE followups SET sent_text=?, status='closed', outcome=? WHERE id=?",
                         (reply[:1200], outc, fid))
        else:
            conn.execute("UPDATE followups SET sent_text=? WHERE id=?", (reply[:1200], fid))
        return
    rev = None
    if outc is None:
        rev = parse_time_spec(nxt_arg if nxt_arg is not None else "+4h", now, 4 * 3600, settings)
        if not rev or rev <= now:
            rev = now + 3600
    mid = f"botchat:{did}"
    if outc:
        conn.execute("UPDATE followups SET sends=?, sent_at=?, last_sent_at=?, sent_msg_id=?, sent_text=?, status='closed', outcome=? WHERE id=?",
                     (ns, ts, ts, mid, reply[:1200], outc, fid))
    else:
        conn.execute("UPDATE followups SET sends=?, sent_at=?, last_sent_at=?, sent_msg_id=?, sent_text=?, revisit_at=? WHERE id=?",
                     (ns, ts, ts, mid, reply[:1200], rev, fid))


def _has_send_event(conn, did) -> bool:
    for (raw,) in conn.execute("SELECT detail FROM events WHERE kind='send' AND detail LIKE ?", (f'%"{did}"%',)).fetchall():
        try:
            if json.loads(raw or "{}").get("delivery_id") == did:
                return True
        except Exception:
            pass
    return False


def reconcile_pending(conn, settings, now) -> dict:
    pending = kv_json(conn, "pending_receipts", {}) or {}
    if not isinstance(pending, dict) or not pending:
        return {"checked": 0, "settled": 0, "failed": 0}
    stats = {"checked": 0, "settled": 0, "failed": 0}
    changed = False
    due_pending = []
    for did in list(pending.keys()):
        rec = pending.get(did)
        if not isinstance(rec, dict):
            pending.pop(did, None)
            changed = True
            continue
        try:
            ts = float(rec.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        if ts and ts < now - 86400:
            pending.pop(did, None)
            changed = True
            continue
        if rec.get("state") != "pending" or now - ts < 45:
            continue
        due_pending.append((did, rec, ts))

    rmap = query_deliveries([x[0] for x in due_pending]) if due_pending else {}
    for did, rec, ts in due_pending:
        receipt = rmap.get(did) if isinstance(rmap, dict) else None
        if not isinstance(receipt, dict) or not receipt:
            continue
        stats["checked"] += 1
        ids = rec.get("ids") or []
        counted = rec.get("counted", True) is not False
        st = receipt.get("status")
        if st in TERMINAL_FAIL or receipt.get("refused") is True:
            if counted:
                _revert_items(conn, ids, now, silent=False)
            else:
                _defer_items(conn, ids, now, 1800)
            rec.update({"state": "done", "result": "failed_reverted"})
            log_event(conn, "send_reverted", {"delivery_id": did, "ids": ids, "result": "failed_reverted", "counted": counted}, now)
            stats["failed"] += 1
            changed = True
        elif st == "settled":
            reply = extract_reply(receipt)
            if reply:
                for fid in ids:
                    r = conn.execute("SELECT * FROM followups WHERE id=?", (fid,)).fetchone()
                    if r and r["status"] == "active":
                        _apply_settled_reply(conn, r, rec, ts, did, reply, now, settings)
                rec.update({"state": "done", "result": "settled"})
                stats["settled"] += 1
                if not counted and not _has_send_event(conn, did):  # ambiguous 事后确认送达 -> 此时才计费
                    whys = []
                    if ids:
                        q = "SELECT why FROM followups WHERE id IN (%s)" % ",".join("?" * len(ids))
                        whys = [x[0] for x in conn.execute(q, ids).fetchall()]
                    det = {"ids": ids, "whys": whys, "text": reply[:1200], "intent": "", "via": "bot_chat",
                           "delivery_id": did, "message_id": f"botchat:{did}", "reconciled": True,
                           "charged": bool(rec["charged"]) if "charged" in rec else bool(rec.get("ping"))}
                    if rec.get("ping"):
                        det["ping"] = True
                    log_event(conn, "send", det, ts)
            else:
                if counted:
                    _revert_items(conn, ids, now, silent=True)
                else:
                    _defer_items(conn, ids, now, 3600)
                rec.update({"state": "done", "result": "main_silent"})
            changed = True
    if changed:
        kv_set(conn, "pending_receipts", json.dumps(pending, ensure_ascii=False))
        conn.commit()
    return stats
