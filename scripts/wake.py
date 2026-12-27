"""纯只读确定性 monitor：quiet 或 work <fp16> b<30min桶号>（30 分钟退避桶根治死锁）。"""
import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cadence  # noqa: E402
from board import db_path, kv_float, load_settings, now_ts  # noqa: E402
from gates import is_charged, is_night, is_silenced, open_outing_window, send_block, sendable_due_rows  # noqa: E402
from intake import count_new_owner_messages, find_cron_fires, parse_iso_safe  # noqa: E402


def wake_line(now: float | None = None) -> str:
    now = now_ts() if now is None else float(now)
    p = db_path()
    if not p.is_file():
        return "quiet"
    conn = None
    try:
        conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
    except sqlite3.Error:
        if conn is not None:
            conn.close()
        return "quiet"
    try:
        settings = load_settings()
        if is_night(settings, now) or is_silenced(conn, now):
            return "quiet"
        materials = []
        fires = find_cron_fires(conn, settings, now) if settings.get("reminder_echo", True) else []
        if fires:
            materials.append(["cron", sorted(f["fire_id"] for f in fires)])
        blocked, _ = send_block(conn, settings, now)
        if not blocked:
            rows = sendable_due_rows(conn, settings, now)
            if rows:
                gate_ok = cadence.charge_gate(conn, settings, now)[0]
                allowed = [r for r in rows if (not is_charged(r)) or gate_ok]
                if allowed:
                    materials.append(["due", [[r["id"], int(r["revisit_at"]), r["sends"]] for r in allowed]])
                if not gate_ok:
                    defer_ids = sorted(int(r["id"]) for r in rows if is_charged(r))
                    if defer_ids:
                        materials.append(["defer", defer_ids])
            expired = sorted(int(r[0]) for r in conn.execute(
                "SELECT id FROM followups WHERE status='active' AND expires_at IS NOT NULL AND expires_at < ?", (now,)).fetchall())
            if expired:
                materials.append(["expire", expired])
        try:
            interval = float(settings.get("capture_interval_minutes") or 45) * 60
        except (TypeError, ValueError):
            interval = 45 * 60
        last_digest = kv_float(conn, "last_digest_at", 0.0)
        wm = kv_float(conn, "watermark", now - 6 * 3600)
        if now - last_digest >= interval and count_new_owner_messages(settings, wm, now) >= 1:
            materials.append(["cap", int(wm)])
        wid = open_outing_window(conn, settings, now, consume=False)
        if wid:
            materials.append(["go", wid])
        pwid = cadence.open_ping_window(conn, settings, now, consume=False)
        if pwid:
            materials.append(["ping", pwid])
        if not materials:
            return "quiet"
        fp = hashlib.sha256(json.dumps(materials, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        return "work " + fp + " b" + str(int(now // (30 * 60)))
    except Exception:
        return "quiet"
    finally:
        conn.close()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--now")
    args = ap.parse_args()
    ts = now_ts()
    if args.now:
        try:
            ts = float(args.now)
        except ValueError:
            from board import load_settings as ls
            ts = parse_iso_safe(args.now, ls()) or now_ts()
    print(wake_line(ts))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
