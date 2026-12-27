"""Hermes proactive companion plugin entry: registers /followups and stay_silent."""
import os
import subprocess
import sys
from pathlib import Path

USAGE = "用法：/followups [list [--all] | log | doctor | close <id...> | pause [2h] | resume | interests [list | add <text...> | remove <text...> | reset]]"
DENIED = "只有主人能用这个命令。"

_STAY_SILENT_SCHEMA = {
    "type": "object",
    "properties": {
        "for": {"type": "string", "description": "静默时长，如 30m、4h（默认 30m）"},
        "until": {"type": "string", "description": "可选，静默到某个 ISO 时间"},
        "reason": {"type": "string", "description": "为什么现在需要安静"},
    },
    "required": [],
}

sys.path.insert(0, str(Path(__file__).resolve().parent / "scripts"))


def _plugin_root() -> Path:
    home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
    cand = home / "plugins" / "hermes-autonomous"
    if (cand / "scripts" / "followups.py").is_file():
        return cand
    return Path(__file__).resolve().parent


def _script() -> Path:
    return _plugin_root() / "scripts" / "followups.py"


def _session_env(name: str) -> str:
    try:
        from gateway.session_context import get_session_env
        try:
            val = get_session_env(name, "")
        except TypeError:
            val = get_session_env(name)
        if val is not None:
            return str(val)
    except Exception:
        pass
    return os.environ.get(name, "")


def _is_owner() -> bool:
    uid = _session_env("HERMES_SESSION_USER_ID").strip()
    if not uid:
        return True
    try:
        from board import explicit_owner_ids, load_settings
        from intake import known_owner_user_ids
        settings = load_settings()
        allowed = set(explicit_owner_ids(settings)) | known_owner_user_ids(settings)
        return uid in allowed
    except Exception:
        return False


def _run_cli(args: list, timeout: int = 20) -> str:
    script = _script()
    if not script.is_file():
        return f"找不到脚本：{script}"
    try:
        p = subprocess.run([sys.executable, str(script)] + args, capture_output=True,
                           text=True, encoding="utf-8", timeout=timeout, env=os.environ.copy())
        out = (p.stdout or "").strip()
        if out:
            return out
        err = (p.stderr or "").strip().splitlines()
        return f"执行失败：{err[-1] if err else ('exit ' + str(p.returncode))}"
    except subprocess.TimeoutExpired:
        return "操作超时，请稍后重试。"
    except Exception as e:
        return f"操作出错：{e}"


def _handle_command(raw_args="", **kwargs) -> str:
    try:
        if isinstance(raw_args, dict):
            raw_args = raw_args.get("args") or raw_args.get("raw_args") or ""
        if not _is_owner():
            return DENIED
        tokens = str(raw_args or "").split()
        if not tokens:
            return _run_cli(["list"])
        sub = tokens[0].lower()
        if sub == "list":
            return _run_cli(["list"] + (["--all"] if any(t in ("all", "--all") for t in tokens[1:]) else []))
        if sub == "log":
            return _run_cli(["log"])
        if sub == "doctor":
            return _run_cli(["doctor"], timeout=60)
        if sub == "close":
            ids = [t for t in tokens[1:] if t.isdigit()]
            return _run_cli(["close"] + ids) if ids else USAGE
        if sub == "pause":
            dur = tokens[1] if len(tokens) > 1 and not tokens[1].startswith("-") else "2h"
            return _run_cli(["silence", "--for", dur, "--source", "owner", "--reason", "owner pause"])
        if sub == "resume":
            return _run_cli(["silence", "--owner-resume", "--source", "owner"])
        if sub == "interests":
            return _run_cli(["interests"] + tokens[1:])
        return USAGE
    except Exception as e:
        return f"命令执行异常：{e}"


def _handle_stay_silent(args: dict | None = None, **kwargs) -> str:
    try:
        a = args if isinstance(args, dict) else {}
        cmd = ["silence", "--source", "model"]
        for_s, until, reason = str(a.get("for") or "").strip(), str(a.get("until") or "").strip(), str(a.get("reason") or "").strip()
        if for_s:
            cmd += ["--for", for_s]
        if until:
            cmd += ["--until", until]
        if not for_s and not until:
            cmd += ["--for", "30m"]
        if reason:
            cmd += ["--reason", reason]
        return _run_cli(cmd, timeout=20)
    except Exception as e:
        return f"静默设置异常：{e}"


def register(ctx) -> None:
    ctx.register_command("followups", _handle_command,
                         description="查看和管理主动关心看板（list/log/doctor/close/pause/resume/interests）",
                         args_hint="[list [--all] | log | doctor | close <id...> | pause [2h] | resume | interests [list | add <text...> | remove <text...> | reset]]")
    ctx.register_tool(name="stay_silent", toolset="hermes_autonomy", schema=_STAY_SILENT_SCHEMA,
                      handler=_handle_stay_silent, description="让助手安静一段时间（默认 30 分钟），期间不发主动消息。")


__all__ = ["register"]
