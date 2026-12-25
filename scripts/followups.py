#!/usr/bin/env python3
"""薄 CLI 壳：参数解析、调用 board/intake/gates/sender/mood/review 并格式化输出。"""
import argparse
import json
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import board  # noqa: E402
from board import (connect, kv_get, kv_set, load_settings, now_ts, parse_time_spec,  # noqa: E402
                   save_settings, set_silence, silence_until, to_iso)
from gates import is_silenced  # noqa: E402
from intake import known_owner_user_ids  # noqa: E402
from review import apply_payload, build_digest  # noqa: E402
from sender import hermes_command, send_items  # noqa: E402


def _emit(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False))


def _setup(args, settings: dict, now: float) -> int:
    mapping = {"dm_target": "dm_target", "deliver_via": "deliver_via", "timezone": "timezone", "quiet_hours": "quiet_hours",
               "share_daily_max": "share_daily_max", "cooldown_minutes": "cooldown_minutes",
               "capture_interval_minutes": "capture_interval_minutes", "assistant_name": "assistant_name",
               "owner_name": "owner_name"}
    for arg_name, key in mapping.items():
        v = getattr(args, arg_name)
        if v is not None:
            settings[key] = v
    for key in ("mood", "outing", "multi_channel", "reminder_echo"):
        v = getattr(args, key)
        if v is not None:
            settings[key] = v
    if args.owner_ids is not None:
        settings["owner_ids"] = [x.strip() for x in args.owner_ids.split(",") if x.strip()]
    if not settings.get("outing_salt"):
        import uuid
        settings["outing_salt"] = uuid.uuid4().hex
    save_settings(settings)
    conn = connect()
    conn.close()
    _emit({**settings, "ok": True, "settings": settings})
    return 0


def _log(settings, now, n: int) -> str:
    conn = connect()
    total = conn.execute("SELECT COUNT(*) FROM events WHERE kind='send'").fetchone()[0]
    lines = [f"累计已发出主动 DM：{total} 条（最近 {n} 条明细如下）"]
    rows = conn.execute("SELECT ts, detail FROM events WHERE kind='send' ORDER BY id DESC LIMIT ?", (n,)).fetchall()
    if not rows:
        lines.append("（还没有真实发送记录）")
    for r in reversed(rows):
        try:
            d = json.loads(r["detail"])
            lines.append(f"- {to_iso(r['ts'], settings)} ids={d.get('ids')} 文本：{d.get('text')}")
        except Exception:
            pass
    closes = conn.execute("SELECT ts, kind, detail FROM events WHERE kind IN ('close','auto_snooze') ORDER BY id DESC LIMIT ?", (max(5, n // 2),)).fetchall()
    if closes:
        lines.append("最近关闭/自动推迟：")
        for r in reversed(closes):
            lines.append(f"- {to_iso(r['ts'], settings)} [{r['kind']}] {r['detail']}")
    errs = conn.execute("SELECT ts, ids, error FROM send_errors ORDER BY id DESC LIMIT 5").fetchall()
    if errs:
        lines.append("最近发送失败：")
        for r in reversed(errs):
            lines.append(f"- {to_iso(r['ts'], settings)} ids={r['ids']} {r['error']}")
    conn.close()
    return "\n".join(lines)


def _list(settings, now, show_all: bool) -> str:
    conn = connect()
    q = "SELECT * FROM followups" + ("" if show_all else " WHERE status='active'") + " ORDER BY CASE WHEN status='active' THEN 0 ELSE 1 END, revisit_at, id"
    rows = conn.execute(q).fetchall()
    out = [f"{'全部' if show_all else '活跃'}条目 {len(rows)} 条："]
    for r in rows:
        out.append(f"#{r['id']} [{r['status']}/{r['why']}/{r['contract']}] 下次 {to_iso(r['revisit_at'], settings)} 已发 {r['sends'] or 0} 次 outcome={r['outcome'] or '-'} | {r['subject']}")
    conn.close()
    return "\n".join(out)


def _doctor(settings) -> dict:
    sdb, jpath = board.state_db_path(), board.jobs_path()
    tables_ok = False
    if sdb.is_file():
        import sqlite3
        try:
            c = sqlite3.connect(f"file:{sdb.as_posix()}?mode=ro", uri=True, timeout=5)
            tabs = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            tables_ok = {"sessions", "messages"} <= tabs
            c.close()
        except Exception:
            tables_ok = False
    hbin = os.environ.get("AUTONOMY_HERMES_BIN") or shutil.which("hermes") or (hermes_command()[0] if hermes_command()[0] != sys.executable else None)
    dv = settings.get("deliver_via") if settings.get("deliver_via") == "push" else "bot_chat"
    plugin_bridge = Path(__file__).resolve().with_name("deliver_botchat.py")
    agent_root = Path(os.environ.get("HERMES_AGENT_SRC") or (Path.home() / ".hermes" / "hermes-agent"))
    venv_py = Path.home() / ".hermes" / "hermes-agent" / "venv" / "bin" / "python3"
    bridge_ok = plugin_bridge.is_file() and ((agent_root / "bots" / "live_delivery.py").is_file() or venv_py.is_file())
    checks = {
        "settings_readable": board.settings_path().is_file(),
        "deliver_via": dv,
        "bot_chat_bridge_available": bool(bridge_ok),
        "dm_target": settings.get("dm_target"),
        "state_db_exists": sdb.is_file(), "state_db_tables_ok": tables_ok,
        "jobs_json_exists": jpath.is_file(),
        "hermes_bin": hbin, "hermes_found": bool(hbin and (os.path.isfile(hbin) or shutil.which(hbin))),
        "switches": {k: settings.get(k) for k in ("mood", "outing", "multi_channel", "reminder_echo")},
    }
    ok = bool(tables_ok and (dv == "bot_chat" or checks["dm_target"]))
    out = {"ok": ok, "deliver_via": dv, "checks": checks}
    if dv == "bot_chat" and not bridge_ok:
        out["hint"] = 'bot_chat bridge not found; set deliver_via="push" (and dm_target) as a fallback'
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="followups")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("digest")
    d.add_argument("--hours", type=float, default=None)
    a = sub.add_parser("apply")
    a.add_argument("--file", default="-")
    s = sub.add_parser("send")
    s.add_argument("--ids", required=True)
    s.add_argument("--text", default=None)
    s.add_argument("--text-file", default=None)
    s.add_argument("--next", dest="next_arg", default=None)
    st = sub.add_parser("setup")
    st.add_argument("--deliver-via", dest="deliver_via", choices=("bot_chat", "push"))
    st.add_argument("--dm-target")
    st.add_argument("--timezone")
    st.add_argument("--owner-ids")
    st.add_argument("--assistant-name")
    st.add_argument("--owner-name")
    for flag in ("mood", "outing", "multi_channel", "reminder_echo"):
        st.add_argument(f"--{flag.replace('_', '-')}", dest=flag, action=argparse.BooleanOptionalAction, default=None)
    st.add_argument("--share-daily-max", type=int)
    st.add_argument("--cooldown-minutes", type=float)
    st.add_argument("--quiet-hours")
    st.add_argument("--capture-interval-minutes", type=float)
    c = sub.add_parser("close")
    c.add_argument("ids", nargs="+")
    c.add_argument("--note", default="")
    c.add_argument("--outcome", default="closed")
    si = sub.add_parser("silence")
    si.add_argument("--for", dest="for_val")
    si.add_argument("--until")
    si.add_argument("--owner-resume", action="store_true")
    si.add_argument("--off", action="store_true")
    si.add_argument("--reason", default="")
    si.add_argument("--source", default="model")
    lg = sub.add_parser("log")
    lg.add_argument("--n", type=int, default=20)
    ls = sub.add_parser("list")
    ls.add_argument("--all", action="store_true")
    sub.add_parser("doctor")
    cl = sub.add_parser("cleanup")
    cl.add_argument("--older-than", default="3d")
    return p


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    settings = load_settings()
    now = now_ts()
    if args.cmd == "digest":
        conn = connect()
        try:
            payload = build_digest(conn, settings, now, hours=args.hours)
        finally:
            conn.close()
        _emit(payload)
        return 0
    if args.cmd == "apply":
        raw = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
        try:
            data = json.loads(raw)
        except Exception as e:
            _emit({"ok": False, "error": f"invalid JSON: {e}"})
            return 2
        if not isinstance(data, dict):
            _emit({"ok": False, "error": "input JSON must be an object"})
            return 2
        conn = connect()
        try:
            res = apply_payload(conn, settings, data, now)
        finally:
            conn.close()
        _emit(res)
        return 0
    if args.cmd == "send":
        text = args.text
        if args.text_file:
            text = Path(args.text_file).read_text(encoding="utf-8")
        if text is None and not sys.stdin.isatty():
            text = sys.stdin.read()
        conn = connect()
        try:
            res = send_items(conn, settings, args.ids, text or "", next_arg=args.next_arg, now=now)
        finally:
            conn.close()
        _emit(res)
        return 0 if res.get("ok") else 1
    if args.cmd == "setup":
        _setup(args, settings, now)
        return 0
    if args.cmd == "close":
        conn = connect()
        closed, bad = [], []
        for x in args.ids:
            try:
                fid = int(x)
            except ValueError:
                bad.append(x)
                continue
            if board.close_row(conn, fid, args.outcome):
                closed.append(fid)
                board.log_event(conn, "close", {"id": fid, "outcome": args.outcome, "note": args.note}, now)
            else:
                bad.append(fid)
        conn.commit()
        conn.close()
        _emit({"ok": True, "closed": closed, "not_closed": bad, "note": args.note})
        return 0
    if args.cmd == "silence":
        conn = connect()
        if args.owner_resume or args.off:
            set_silence(conn, 0, "", "owner" if args.owner_resume else args.source)
        else:
            until = silence_until(conn)
            if args.until:
                ts = parse_time_spec(args.until, now, 3600, settings)
                until = ts if ts else until
            elif args.for_val:
                ts = parse_time_spec(args.for_val, now, 1800, settings)
                until = ts if ts else now + 1800
            set_silence(conn, until, args.reason, args.source)
        conn.commit()
        out = {"ok": True, "silence_until": silence_until(conn), "silenced": is_silenced(conn, now), "source": args.source}
        conn.close()
        _emit(out)
        return 0
    if args.cmd == "log":
        print(_log(settings, now, max(1, args.n)))
        return 0
    if args.cmd == "list":
        print(_list(settings, now, args.all))
        return 0
    if args.cmd == "doctor":
        _emit(_doctor(settings))
        return 0
    if args.cmd == "cleanup":
        import re
        raw = str(args.older_than).strip()
        m = re.fullmatch(r"\+?\s*(\d+(?:\.\d+)?)\s*([mhd])", raw)
        if m:
            cutoff = now - float(m.group(1)) * {"m": 60, "h": 3600, "d": 86400}[m.group(2)]
        else:
            try:
                cutoff = now - float(raw) * 86400
            except ValueError:
                cutoff = now - 3 * 86400
        conn = connect()
        cur = conn.execute("UPDATE followups SET status='closed', outcome='cleanup' WHERE status='active' AND why='curiosity' AND created_at < ?", (cutoff,))
        board.log_event(conn, "cleanup", {"closed": cur.rowcount, "cutoff": cutoff}, now)
        conn.commit()
        conn.close()
        _emit({"ok": True, "closed": cur.rowcount})
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
