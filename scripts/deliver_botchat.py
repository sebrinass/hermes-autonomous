#!/usr/bin/env python3
"""由 Hermes venv python 执行的 Bot Chat 投递/回执查询桥：stdout 只输出一个 JSON。"""
import argparse
import contextlib
import io
import json
import os
import sys
from pathlib import Path

RESULT_STATUSES = ("settled", "queued", "claimed", "canonical")


def is_admitted(receipt, message=None) -> bool:
    if not isinstance(receipt, dict) or receipt.get("refused") is True:
        return False
    st = receipt.get("status")
    if st in ("refused", "failed", "cancelled"):
        return False
    if message is not None and "message" in receipt and receipt["message"] != message:
        return False
    adm = receipt.get("admission_id")
    return bool((isinstance(adm, str) and adm.strip()) or adm) or st in RESULT_STATUSES


def _emit(obj) -> None:
    sys.__stdout__.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.__stdout__.flush()


def main(argv=None) -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    default_home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    ap = argparse.ArgumentParser(prog="deliver_botchat")
    ap.add_argument("--home", default=default_home)
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("deliver")
    d.add_argument("--id", required=True)
    d.add_argument("--timeout", type=float, default=20)
    q = sub.add_parser("query")
    q.add_argument("--id", dest="ids", action="append", required=True)
    args = ap.parse_args(argv)

    agent_src = os.environ.get("HERMES_AGENT_SRC") or str(Path.home() / ".hermes" / "hermes-agent")
    sys.path.insert(0, agent_src)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            from bots import live_delivery
    except Exception as e:
        _emit({"ok": False, "stage": "import", "error": f"{type(e).__name__}: {e}"})
        return 1

    home = args.home
    if args.cmd == "query":
        ids = list(dict.fromkeys(x.strip() for part in args.ids for x in part.split(",") if x.strip()))
        receipts = {}
        for did in ids:
            try:
                with contextlib.redirect_stdout(buf):
                    r = live_delivery.read_delivery_result(home, did)
                receipts[did] = r if isinstance(r, dict) else None
            except Exception:
                receipts[did] = None
        out = {"ok": True, "receipts": receipts}
        if len(ids) == 1:
            out["receipt"] = receipts.get(ids[0])
        _emit(out)
        return 0

    message = sys.stdin.read()
    timeout_s = max(0.0, min(25.0, float(args.timeout)))
    try:
        with contextlib.redirect_stdout(buf):
            owner = live_delivery.find_canonical_live_owner(home)
    except Exception as e:
        _emit({"ok": False, "stage": "discover", "error": f"{type(e).__name__}: {e}"})
        return 1
    if not owner:
        _emit({"ok": False, "stage": "discover", "error": "no canonical bot chat"})
        return 1

    predial_excs = tuple({ValueError, getattr(live_delivery, "PreDialError", ValueError)})
    try:
        with contextlib.redirect_stdout(buf):
            receipt = live_delivery.deliver_to_live_owner(
                home, owner, message, delivery_id=args.id, presentation="notice")
    except predial_excs as e:
        _emit({"ok": False, "stage": "predial", "retryable": True, "error": f"{type(e).__name__}: {e}"})
        return 1
    except Exception as e:
        _emit({"ok": False, "stage": "deliver", "ambiguous": True, "error": f"{type(e).__name__}: {e}"})
        return 1

    if is_admitted(receipt, message) and timeout_s > 0 and isinstance(receipt, dict) and receipt.get("status") != "settled":
        try:
            with contextlib.redirect_stdout(buf):
                r2 = live_delivery.await_delivery(home, args.id, timeout_s)
            if isinstance(r2, dict):
                receipt = r2
        except Exception:
            pass

    if is_admitted(receipt, message):
        _emit({"ok": True, "receipt": receipt, "admitted": True})
        return 0
    err = None
    if isinstance(receipt, dict):
        if "message" in receipt and receipt["message"] != message:
            err = "receipt message mismatch"
        err = err or receipt.get("error") or receipt.get("reason") or f"status={receipt.get('status')}"
    _emit({"ok": False, "stage": "rejected", "receipt": receipt, "admitted": False,
           "error": str(err or "not admitted")[:500]})
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
