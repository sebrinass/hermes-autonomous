"""hermes-autonomous — proactive follow-ups and a private diary for Hermes Agent.

The plugin is deliberately thin: one ``/followups`` command to look at and edit
the board, and one ``/diary`` command plus three ``bubu_diary`` tools to read,
append to and search the agent's own notebook. Nothing runs on its own — the
review loop is an ordinary Hermes cron job that runs
``scripts/followups.py digest`` and then follows ``prompts/review.md``; the
cheap wake gate is ``scripts/wake.py``; the diary engine is
``scripts/diary.py``.

No hooks, no background threads, no network calls, no credentials.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "scripts" / "followups.py"
DIARY_SCRIPT = Path(__file__).resolve().parent / "scripts" / "diary.py"
# silence.py is imported by followups.py and by the stay_silent handler below; the
# bundled scripts directory is not on sys.path inside the gateway, so put it there.
if str(SCRIPT.parent) not in sys.path:
    sys.path.insert(0, str(SCRIPT.parent))


def _hermes_home() -> str:
    """The gateway's current profile home, so the helper reads the same board."""
    try:
        from hermes_constants import get_hermes_home
        return str(get_hermes_home())
    except Exception:  # noqa: BLE001 - outside Hermes, or an older Hermes
        return os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")

def _session_env(name: str) -> str:
    """The calling session's variable: the gateway binds these per turn, so prefer
    its accessor over os.environ (which may belong to another session or none)."""
    try:
        from gateway.session_context import get_session_env
        return str(get_session_env(name, "") or "")
    except Exception:  # noqa: BLE001 - outside the gateway, or an older Hermes
        return os.environ.get(name, "")


def _owner_ids(home: str) -> list[str]:
    """Same lookup and parsing as followups.py: AUTONOMY_OWNER_ID, then settings.json.
    One person can own several channel identities, so the value may be a
    comma-separated list."""
    raw = os.environ.get("AUTONOMY_OWNER_ID", "")
    if not raw:
        try:
            p = Path(home) / "plugin-data" / "hermes-autonomous" / "settings.json"
            raw = str(json.loads(p.read_text(encoding="utf-8")).get("owner_id") or "")
        except Exception:  # noqa: BLE001 - not set up yet, or unreadable
            return []
    ids: list[str] = []
    for part in raw.split(","):
        part = part.strip()
        if part and part not in ids:
            ids.append(part)
    return ids


# ---------------------------------------------------------------------------
# Diary engine (bundled scripts/diary.py, loaded in-process)
# ---------------------------------------------------------------------------

ENGINE_MODULE_NAME = "_bubu_diary_engine"
_ENGINE = None
_ENGINE_PATH = None


class EngineNotInstalled(RuntimeError):
    """Raised when the bundled diary engine cannot be found/imported."""


def _reset_engine_cache() -> None:
    """Forget the loaded engine. Private: used by tests and future reloads."""
    global _ENGINE, _ENGINE_PATH
    _ENGINE = None
    _ENGINE_PATH = None
    sys.modules.pop(ENGINE_MODULE_NAME, None)


def _load_engine():
    global _ENGINE, _ENGINE_PATH
    path = str(DIARY_SCRIPT)
    if _ENGINE is not None and _ENGINE_PATH == path:
        return _ENGINE
    if not os.path.isfile(path):
        raise EngineNotInstalled("bubu-diary 引擎未安装：%s 不存在" % path)

    spec = importlib.util.spec_from_file_location(ENGINE_MODULE_NAME, path)
    if spec is None or spec.loader is None:
        raise EngineNotInstalled("bubu-diary 引擎无法加载：%s" % path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[ENGINE_MODULE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(ENGINE_MODULE_NAME, None)
        raise
    _ENGINE = module
    _ENGINE_PATH = path
    return module


@contextmanager
def _diary_env():
    """Make the engine read the current profile's diary home.

    The engine only knows ``BUBU_DIARY_HOME`` (not ``HERMES_HOME``), so when
    the caller has not set an explicit diary home, point it at
    ``<hermes_home>/bubu-diary`` for this call and restore the environment
    afterwards. Tests and users who set ``BUBU_DIARY_HOME`` keep full control.
    """
    if os.environ.get("BUBU_DIARY_HOME", "").strip():
        yield
        return
    old = os.environ.get("BUBU_DIARY_HOME")
    os.environ["BUBU_DIARY_HOME"] = str(Path(_hermes_home()) / "bubu-diary")
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("BUBU_DIARY_HOME", None)
        else:
            os.environ["BUBU_DIARY_HOME"] = old


# ---------------------------------------------------------------------------
# Diary handlers (never raise; readable strings for errors)
# ---------------------------------------------------------------------------

def _one_line(exc: BaseException) -> str:
    text = str(exc).strip()
    if not text:
        return exc.__class__.__name__
    line = text.splitlines()[0].strip()
    return line[:300]


def _error(prefix: str, exc: BaseException) -> str:
    return "%s：%s" % (prefix, _one_line(exc))


def _int_arg(args: dict, key: str, default: int) -> int:
    value = args.get(key)
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError("%s 必须是整数" % key)
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError("%s 必须是整数" % key)


def _handle_diary_read(args: dict | None = None, **_kwargs) -> str:
    args = args or {}
    try:
        days = _int_arg(args, "days", 2)
        if days < 1:
            raise ValueError("days 必须 >= 1")
        engine = _load_engine()
        with _diary_env():
            return engine.read_recent(days=days)
    except EngineNotInstalled as exc:
        return str(exc)
    except Exception as exc:  # noqa: BLE001 - tool handlers must never raise
        return _error("bubu-diary 读取失败", exc)


def _handle_diary_write(args: dict | None = None, **_kwargs) -> str:
    args = args or {}
    try:
        text = args.get("text")
        if not isinstance(text, str) or not text.strip():
            return "缺少 text 参数：需要一条非空文本"
        engine = _load_engine()
        with _diary_env():
            result = engine.write_entry(text)
        payload = json.dumps(result, ensure_ascii=False)
        if (
            isinstance(result, dict)
            and result.get("ok") is False
            and result.get("reason") == "daily_limit"
        ):
            limit = result.get("limit")
            return "今天已经写满 %s 条，不再追加。\n%s" % (limit, payload)
        return payload
    except EngineNotInstalled as exc:
        return str(exc)
    except Exception as exc:  # noqa: BLE001 - tool handlers must never raise
        return _error("bubu-diary 写入失败", exc)


def _handle_diary_search(args: dict | None = None, **_kwargs) -> str:
    args = args or {}
    try:
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            return "缺少 query 参数：需要非空查询字符串"
        limit = _int_arg(args, "limit", 20)
        if limit < 1:
            raise ValueError("limit 必须 >= 1")
        engine = _load_engine()
        with _diary_env():
            return engine.search_entries(query, limit=limit)
    except EngineNotInstalled as exc:
        return str(exc)
    except Exception as exc:  # noqa: BLE001 - tool handlers must never raise
        return _error("bubu-diary 搜索失败", exc)


_DIARY_USAGE = (
    "用法：/diary [N | search <query>] —— 空参读今天，N 读最近 N 天（1–30），"
    "search <query> 搜索日记。"
)


def _diary_command(raw_args: str) -> str:
    """Thin chat wrapper over scripts/diary.py: read, or search, the notebook."""
    try:
        home = _hermes_home()
        # The diary is the owner's private notebook; same rule as /followups.
        user_id = _session_env("HERMES_SESSION_USER_ID").strip()
        if user_id and user_id not in _owner_ids(home):
            return DENIED

        text = (raw_args or "").strip()
        action = "read"
        days = 1
        query = ""
        if text:
            parts = text.split(None, 1)
            if parts[0].lower() == "search" and len(parts) == 2 and parts[1].strip():
                action = "search"
                query = parts[1].strip()
            else:
                try:
                    days = int(text)
                except ValueError:
                    return _DIARY_USAGE
                days = max(1, min(days, 30))

        try:
            engine = _load_engine()
            with _diary_env():
                if action == "search":
                    return engine.search_entries(query)
                return engine.read_recent(days=days)
        except EngineNotInstalled as exc:
            return str(exc)
        except Exception as exc:  # noqa: BLE001 - a chat command must never raise
            return _error("bubu-diary 读取失败", exc)
    except Exception as exc:  # noqa: BLE001 - a chat command must never raise
        return _error("bubu-diary 读取失败", exc)


# ---------------------------------------------------------------------------
# Tool schemas
# ---------------------------------------------------------------------------

_DIARY_READ_SCHEMA = {
    "name": "diary_read",
    "description": "读取布布最近的日记，按日期从旧到新。用于醒来时先看昨天的自己。",
    "parameters": {
        "type": "object",
        "properties": {
            "days": {
                "type": "integer",
                "description": "读最近几天，默认 2。",
                "default": 2,
                "minimum": 1,
            }
        },
        "required": [],
        "additionalProperties": False,
    },
}

_DIARY_WRITE_SCHEMA = {
    "name": "diary_write",
    "description": "往今天的日记追加一条观察。只追加，不覆盖；到达当日上限会被拒绝。",
    "parameters": {
        "type": "object",
        "properties": {
            "text": {
                "type": "string",
                "description": "一条具体的观察，一句话；换行会被压成一行。",
                "minLength": 1,
            }
        },
        "required": ["text"],
        "additionalProperties": False,
    },
}

_DIARY_SEARCH_SCHEMA = {
    "name": "diary_search",
    "description": "在全部日记里做纯子串搜索，从新到旧返回命中的条目。",
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "要搜索的文字（纯子串，区分大小写）。",
                "minLength": 1,
            },
            "limit": {
                "type": "integer",
                "description": "最多显示多少条，默认 20。",
                "default": 20,
                "minimum": 1,
            },
        },
        "required": ["query"],
        "additionalProperties": False,
    },
}


# ---------------------------------------------------------------------------
# Silence (stay quiet for a while)
# ---------------------------------------------------------------------------

def silence_tool_enabled() -> bool:
    """Whether the review agent gets the stay_silent tool.

    The tool is how the *model* asks for quiet; it is deliberately optional.
    Turning it off never closes the CLI (``followups.py silence``) or the
    owner's ``/followups pause``, and a silence that is already in force still
    applies to every send path."""
    try:
        env = os.environ.get("AUTONOMY_SILENCE_TOOL", "").strip().lower()
        if env in ("0", "false", "no", "off"):
            return False
        if env in ("1", "true", "yes", "on"):
            return True
        p = Path(_hermes_home()) / "plugin-data" / "hermes-autonomous" / "settings.json"
        return json.loads(p.read_text(encoding="utf-8")).get("silence_tool") is not False
    except Exception:  # noqa: BLE001 - not set up yet, or unreadable
        return True


def _handle_stay_silent(args: dict | None = None, **_kwargs) -> str:
    """Ask for quiet: no DM may go out until then. Returns the silence state.

    Never raises: the review reads the returned string, and a traceback there
    would look like a failed run worth reporting to the owner."""
    args = args or {}
    try:
        reason = str(args.get("reason") or "").strip()
        if not reason:
            return "silence needs a reason: what makes now the wrong time to write"
        cmd = [sys.executable, str(SCRIPT), "silence"]
        for_s = str(args.get("for") or "").strip()
        if for_s:
            cmd += ["--for", for_s]
        until = str(args.get("until") or "").strip()
        if until:
            cmd += ["--until", until]
        cmd += ["--reason", reason]
        env = {**os.environ, "HERMES_HOME": _hermes_home()}
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=20)
        out = (proc.stdout or "").strip()
        if not out:
            err = (proc.stderr or "").strip().splitlines()
            return f"silence: {(err[-1] if err else 'no output')[:300]}"
        return out
    except Exception as exc:  # noqa: BLE001 - a tool handler must never raise
        return _error("silence", exc)


_STAY_SILENT_SCHEMA = {
    "name": "stay_silent",
    "description": "让接下来一段时间不要给主人发任何主动跟进消息（默认 30 分钟）。"
                   "静默期间照常记录、更新跟进板，只是不发消息。",
    "parameters": {
        "type": "object",
        "properties": {
            "for": {
                "type": "string",
                "description": "静默多久，例如 30m / 2h / 3d；不填 = 30 分钟。",
            },
            "until": {
                "type": "string",
                "description": "静默到某个绝对时间（ISO），优先于 for。",
            },
            "reason": {
                "type": "string",
                "description": "为什么现在不该说话，一句话；写进审计日志。",
                "minLength": 1,
                "maxLength": 200,
            },
        },
        "required": ["reason"],
        "additionalProperties": False,
    },
}


DENIED = "This command is only available to the owner."
SHOWN_HERE = "Note: this command's output is shown in the current chat."
_WRITES = {"close", "checked", "outcome", "add", "pause", "resume"}

_USAGE = (
    "Usage: /followups [list|due|why|log|doctor [--fix]|close <id>|checked <id>|outcome <id> --value …"
    "|pause [2h]|resume]\n"
    "No arguments = show everything (including closed). why = muted categories + recent decisions; "
    "log = last 10 reviews and silence changes (--timeline merges the shadow outbox, --days N widens); "
    "doctor = check config and the cron job (read-only), "
    "doctor --fix = repair the cron job in place. pause [2h] = no messages until then; resume lifts it."
)


def _followups_command(raw_args: str) -> str:
    """Thin chat wrapper over scripts/followups.py so the user can see the board."""
    if not SCRIPT.exists():
        return f"Cannot find {SCRIPT} (the plugin directory is incomplete)"

    home = _hermes_home()
    # The board quotes the owner's private chats: in a group anyone can type the
    # command, so only the owner may run it. No user id (CLI, tests) = a local
    # caller, who already has the files.
    user_id = _session_env("HERMES_SESSION_USER_ID").strip()
    chat_type = _session_env("HERMES_SESSION_CHAT_TYPE").strip().lower()
    if user_id and user_id not in _owner_ids(home):
        return DENIED

    args = (raw_args or "").split()
    allowed = {"list", "due", "close", "checked", "outcome", "add", "why", "log", "doctor",
               "pause", "resume"}
    sub = args[0] if args and args[0] in allowed else "list"
    writes = sub in _WRITES or (sub == "doctor" and "--fix" in args)
    note = f"\n{SHOWN_HERE}" if writes and chat_type and chat_type != "dm" else ""
    if sub in ("pause", "resume"):
        # Owner's own silence: the model never writes this key, so it cannot lift it.
        cmd = [sys.executable, str(SCRIPT), "silence", "--source", "owner"]
        if sub == "resume":
            # Lifts everything, including the model's own silence and the persisted
            # copy in settings.json: resume means "speak again".
            cmd += ["--owner-resume", "--reason", "owner resumed"]
        elif len(args) > 1 and args[1]:
            cmd += ["--for", args[1]]
    else:
        cmd = [sys.executable, str(SCRIPT), sub]
        if sub == "list" and "--all" not in args:
            cmd.append("--all")
        cmd += args[1:]

    try:
        env = {**os.environ, "HERMES_HOME": home}
        # doctor shells out to `hermes cron list/edit`; give it room.
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env,
                              timeout=120 if sub == "doctor" else 20)
    except Exception as exc:  # noqa: BLE001 - a chat command must never raise
        return f"Failed to read: {type(exc).__name__}: {exc}{note}"
    out = (proc.stdout or "").strip()
    if out:
        return out + note
    err = (proc.stderr or "").strip().splitlines()
    return (f"Failed to read: {err[-1]}" if err else _USAGE) + note


def register(ctx) -> None:
    ctx.register_command(
        "followups",
        _followups_command,
        description="Show or edit the proactive follow-up board (what I'm quietly tracking)",
        args_hint="[list|due|why|log|doctor [--fix]|close <id>|checked <id>|pause [2h]|resume]",
    )
    ctx.register_command(
        "diary",
        _diary_command,
        description="Read or search my own diary (default: today; N days; search <query>)",
        args_hint="[N | search <query>]",
    )
    ctx.register_tool(
        name="diary_read",
        toolset="bubu_diary",
        schema=_DIARY_READ_SCHEMA,
        handler=_handle_diary_read,
        description="读取布布最近的日记（按日期从旧到新）。",
        emoji="📔",
    )
    ctx.register_tool(
        name="diary_write",
        toolset="bubu_diary",
        schema=_DIARY_WRITE_SCHEMA,
        handler=_handle_diary_write,
        description="往今天的日记追加一条观察，永不覆盖。",
        emoji="📔",
    )
    ctx.register_tool(
        name="diary_search",
        toolset="bubu_diary",
        schema=_DIARY_SEARCH_SCHEMA,
        handler=_handle_diary_search,
        description="在全部日记里搜索命中的条目。",
        emoji="🔎",
    )
    if silence_tool_enabled():
        ctx.register_tool(
            name="stay_silent",
            toolset="bubu_autonomy",
            schema=_STAY_SILENT_SCHEMA,
            handler=_handle_stay_silent,
            description="静默一段时间：期间不发任何主动消息（默认 30 分钟）。",
            emoji="🤫",
        )


__all__ = ["register"]
