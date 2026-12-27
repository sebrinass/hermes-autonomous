"""apply 的新增条目处理：分类、origin/share_kind、周上限、见闻池淘汰与确定性抖动。"""
import cadence
from board import calc_expires, close_row, insert_followup, int_setting, kv_json, log_event, parse_time_spec
from intake import fire_delivered_at


def norm_contract(why, c):
    if why == "share":
        return "notice"
    if c in ("notice", "echo"):
        return c
    return "echo" if c in ("reminder", "care") else "notice"


_WEEKLY_DEFAULTS = {"repo": 1, "video": 2}


def weekly_caps(settings) -> dict:
    """合并 share_weekly_caps 与默认值；脏值（非 dict/空/bool/None/非数值）回退默认，负值夹到 0。"""
    raw = (settings or {}).get("share_weekly_caps")
    out = dict(_WEEKLY_DEFAULTS)
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, bool) or v is None:
                continue
            try:
                out[str(k)] = max(0, int(float(v)))
            except (TypeError, ValueError):
                continue
    return out


def weekly_block(conn, settings, now) -> dict:
    caps = weekly_caps(settings)
    since = now - 7 * 86400

    def _used(kind):
        return conn.execute("SELECT COUNT(*) FROM followups WHERE why='share' AND share_kind=? AND created_at>=?",
                            (kind, since)).fetchone()[0]
    return {"repo_used": _used("repo"), "repo_max": caps["repo"],
            "video_used": _used("video"), "video_max": caps["video"]}


def process_adds(conn, settings, raw_adds, now, skipped) -> tuple:
    added, existing, evicted = [], [], []
    adds = raw_adds
    if not isinstance(adds, list):
        skipped.append({"where": "add", "error": "add must be a list"})
        adds = []
    cmap = kv_json(conn, "offered_cron_map", {}) or {}
    caps = weekly_caps(settings)
    for i, raw in enumerate(adds[:200]):
        try:
            if not isinstance(raw, dict):
                raise ValueError("add item must be object")
            subject = str(raw.get("subject") or "").strip()
            if not subject:
                raise ValueError("missing subject")
            fire_id = str(raw.get("fire_id") or "").strip() or None
            why = str(raw.get("why") or ("care" if (raw.get("contract") == "echo" or fire_id) else "curiosity"))
            contract = "echo" if fire_id else norm_contract(why, raw.get("contract"))
            origin_in = raw.get("origin")
            origin = origin_in if origin_in in ("outing", "chat") else ("cron" if fire_id else "chat")
            share_kind = None
            if why == "share":
                contract = "notice"
                sk = raw.get("share_kind")
                share_kind = sk if sk in ("repo", "video", "news", "other") else "other"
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
            if why == "share" and share_kind in caps:
                used = conn.execute(
                    "SELECT COUNT(*) FROM followups WHERE why='share' AND share_kind=? AND created_at>=?",
                    (share_kind, now - 7 * 86400)).fetchone()[0]
                if used >= caps[share_kind]:
                    skipped.append({"where": "add", "index": i, "reason": "weekly_cap", "kind": share_kind})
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
            key = str(raw["key"]) if raw.get("key") else None
            exempt = why == "utility" or origin == "cron"
            if not exempt and revisit > now + 60:
                revisit = cadence.apply_jitter(revisit, key or source_ref or subject, settings, now)
            row = {
                "key": key, "why": why, "contract": contract,
                "subject": subject, "quote": str(raw.get("quote") or "")[:2000], "hint": str(raw.get("hint") or "")[:1000],
                "revisit_at": revisit, "expires_at": calc_expires(raw.get("expires_at"), why, revisit, now, settings),
                "sends": 1 if sent_init else 0, "sent_at": sent_init, "last_sent_at": sent_init,
                "source": "outing" if origin == "outing" else ("cron" if fire_id else "chat"),
                "source_ref": source_ref, "origin": origin, "share_kind": share_kind,
            }
            if origin == "outing":
                max_out = int_setting(settings, "outing_pool_max", 6, 1, 100)
                act = conn.execute("SELECT id FROM followups WHERE status='active' AND origin='outing' ORDER BY created_at ASC, id ASC").fetchall()
                need = len(act) - max_out + 1
                ev_ids = []
                for rr in act[:max(0, need)]:
                    if close_row(conn, rr[0], "evicted"):
                        ev_ids.append(rr[0])
                if ev_ids:
                    evicted.extend(ev_ids)
                    log_event(conn, "evict", {"ids": ev_ids, "new_subject": subject}, now)
            nid = insert_followup(conn, row, now, settings)
            added.append(nid)
        except Exception as e:
            skipped.append({"where": "add", "index": i, "error": str(e)[:200]})
    return added, existing, evicted
