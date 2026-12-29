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
from board import (connect, load_settings, now_ts, parse_time_spec,  # noqa: E402
                   save_settings, set_silence, silence_until)
from gates import is_silenced  # noqa: E402
from review import apply_payload, build_digest  # noqa: E402
from sender import hermes_command, send_items, send_ping  # noqa: E402
from views import notes_cli as _notes_cli, render_list as _list, render_log as _log  # noqa: E402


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
    if args.interests is not None:
        settings["interests"] = board.interests_list({"interests": args.interests})
    if args.daily_chat_max is not None:
        settings["daily_chat_max"] = board.int_setting({"daily_chat_max": args.daily_chat_max}, "daily_chat_max", 2, 0, 2)
    if args.chat_ping is not None:
        settings["chat_ping"] = bool(args.chat_ping)
    if args.outing_pool_max is not None:
        settings["outing_pool_max"] = board.int_setting({"outing_pool_max": args.outing_pool_max}, "outing_pool_max", 6, 1, 100)
    for key, lo, hi in (("chat_min_gap_minutes", 0.0, 1440.0), ("chat_jitter_minutes", 0.0, 1440.0), ("chat_ping_idle_hours", 0.0, 168.0)):
        v = getattr(args, key)
        if v is not None:
            settings[key] = max(lo, min(hi, float(v)))
    if not settings.get("outing_salt"):
        import uuid
        settings["outing_salt"] = uuid.uuid4().hex
    save_settings(settings)
    conn = connect()
    conn.close()
    _emit({**settings, "ok": True, "settings": settings})
    return 0


def _interests(args, settings: dict) -> int:
    cur = board.interests_list(settings)
    action = args.action
    if action == "reset":
        cur = list(board.DEFAULT_INTERESTS)
    elif action in ("add", "remove"):
        text = " ".join(args.text).strip()
        if not text:
            _emit({"ok": False, "error": "empty interest text", "interests": cur})
            return 1
        if action == "add":
            if text not in cur:
                cur.append(text)
            cur = cur[:20]
        elif text in cur:
            cur.remove(text)
        else:
            matches = [x for x in cur if text in x]
            if len(matches) == 1:
                cur.remove(matches[0])
            else:
                _emit({"ok": False, "error": "not found", "interests": cur})
                return 1
    elif action != "list":
        _emit({"ok": False, "error": "unknown interests action", "interests": cur})
        return 1
    settings["interests"] = cur
    save_settings(settings)
    _emit({"ok": True, "interests": cur})
    return 0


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
        "interests": len(board.interests_list(settings)),
        "daily_chat_max": board.int_setting(settings, "daily_chat_max", 2, 0, 2),
        "chat_ping": bool(settings.get("chat_ping", True)),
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
    s.add_argument("--ids", default=None)
    s.add_argument("--ping", action="store_true")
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
    st.add_argument("--interests")
    st.add_argument("--daily-chat-max", dest="daily_chat_max", type=int)
    st.add_argument("--chat-ping", dest="chat_ping", action=argparse.BooleanOptionalAction, default=None)
    st.add_argument("--outing-pool-max", dest="outing_pool_max", type=int)
    st.add_argument("--chat-min-gap-minutes", dest="chat_min_gap_minutes", type=float)
    st.add_argument("--chat-jitter-minutes", dest="chat_jitter_minutes", type=float)
    st.add_argument("--chat-ping-idle-hours", dest="chat_ping_idle_hours", type=float)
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
    ip = sub.add_parser("interests")
    ip.add_argument("action", nargs="?", default="list", choices=("list", "add", "remove", "reset"))
    ip.add_argument("text", nargs="*")
    cl = sub.add_parser("cleanup")
    cl.add_argument("--older-than", default="3d")
    nt = sub.add_parser("notes")
    nt.add_argument("action", nargs="?", default="list", choices=("list", "del", "delete", "clear-facts"))
    nt.add_argument("id", nargs="?")
    nt.add_argument("--limit", type=int, default=None)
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
        if args.ping and args.ids is not None:
            _emit({"ok": False, "error": "invalid args: --ping takes no --ids"})
            return 2
        text = args.text
        if args.text_file:
            text = Path(args.text_file).read_text(encoding="utf-8")
        if text is None and not sys.stdin.isatty():
            text = sys.stdin.read()
        conn = connect()
        try:
            if args.ping:
                res = send_ping(conn, settings, text or "", now)
            else:
                res = send_items(conn, settings, args.ids, text or "", next_arg=args.next_arg, now=now)
        finally:
            conn.close()
        _emit(res)
        return 0 if res.get("ok") else 1
    if args.cmd == "notes":
        return _notes_cli(args, settings)
    if args.cmd == "interests":
        return _interests(args, settings)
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
