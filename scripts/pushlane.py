"""旧 push 回退通道：解析 hermes CLI 路径与 JSON 尾回执、单次发送。"""
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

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


def last_doc(out: str):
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


def raw_send(settings, body, now):
    """返回 (message_id, target, err_record, err_out)；失败时 message_id 为 None。"""
    target = str(settings.get("dm_target") or "").strip()
    hcmd = hermes_command()
    args = ["send", "--to", target, "--json", "--file", "-"]
    try:
        try:
            p = subprocess.run(hcmd + args, input=body, capture_output=True, text=True,
                               encoding="utf-8", timeout=SEND_TIMEOUT)
        except OSError:
            p = subprocess.run([sys.executable, hcmd[0]] + args, input=body, capture_output=True,
                               text=True, encoding="utf-8", timeout=SEND_TIMEOUT)
    except Exception as e:
        return None, target, f"spawn failed: {e}", f"hermes spawn failed: {e}"
    doc = last_doc(p.stdout or "")
    ok_doc = (p.returncode == 0 and isinstance(doc, dict) and doc.get("success") is True
              and not doc.get("error") and not doc.get("skipped"))
    mid = str((doc or {}).get("message_id") or "").strip() if ok_doc else ""
    if ok_doc and not mid and target.split(":", 1)[0].strip().lower() == "push":
        mid = f"push-{int(now * 1000)}-{uuid.uuid4().hex[:8]}"
    if not ok_doc or not mid:
        err = (doc or {}).get("error") or (doc or {}).get("reason") or (p.stderr or "").strip() or (p.stdout or "").strip() or f"exit {p.returncode}"
        return None, target, str(err), f"send failed: {str(err)[:300]}"
    return mid, target, None, None
