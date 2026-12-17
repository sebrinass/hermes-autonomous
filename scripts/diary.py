#!/usr/bin/env python3
"""bubu diary engine for hermes-autonomous: append-only markdown diary (stdlib only)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover - Python 3.9+ always has zoneinfo
    ZoneInfo = None  # type: ignore[assignment]
    ZoneInfoNotFoundError = Exception  # type: ignore[assignment,misc]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

KEY_ORDER = (
    "HOME",
    "DIARY_DIR",
    "MAX_ENTRIES_PER_DAY",
    "READ_DAYS",
    "TIMEZONE",
)

DEFAULT_HOME = "~/.hermes/bubu-diary"

DEFAULTS: Dict[str, str] = {
    "HOME": DEFAULT_HOME,
    "DIARY_DIR": "diary",
    "MAX_ENTRIES_PER_DAY": "6",
    "READ_DAYS": "2",
    "TIMEZONE": "",
}

ENV_VARS: Dict[str, str] = {
    "HOME": "BUBU_DIARY_HOME",
    "DIARY_DIR": "BUBU_DIARY_DIR",
    "MAX_ENTRIES_PER_DAY": "BUBU_DIARY_MAX_ENTRIES_PER_DAY",
    "READ_DAYS": "BUBU_DIARY_READ_DAYS",
    "TIMEZONE": "BUBU_DIARY_TIMEZONE",
}

INT_KEYS = ("MAX_ENTRIES_PER_DAY", "READ_DAYS")
DAY_FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")
ENTRY_RE = re.compile(r"^- (\d{2}:\d{2})(?: (.*))?$")


class ConfigError(Exception):
    """Raised when configuration values are invalid."""


@dataclass
class Config:
    home: str
    diary_dir: str
    max_entries_per_day: int
    read_days: int
    timezone: str
    config_file: str
    config_file_exists: bool
    sources: Dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Configuration (default < file < env < cli)
# ---------------------------------------------------------------------------

def _resolve_config_path() -> str:
    env_home = os.environ.get("BUBU_DIARY_HOME", "").strip()
    base = env_home if env_home else DEFAULT_HOME
    return os.path.join(os.path.abspath(os.path.expanduser(base)), "config")


def _read_config_file(path: str) -> Tuple[Dict[str, str], bool]:
    if not os.path.isfile(path):
        return {}, False
    values: Dict[str, str] = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, 1):
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if "=" not in line:
                    raise ConfigError(
                        "配置文件第 %d 行缺少 '=': %s" % (lineno, path)
                    )
                key, value = line.split("=", 1)
                key = key.strip().upper()
                if not key:
                    raise ConfigError(
                        "配置文件第 %d 行键为空: %s" % (lineno, path)
                    )
                if key in DEFAULTS:
                    values[key] = value.strip()
    except OSError as exc:
        raise ConfigError("无法读取配置文件 %s: %s" % (path, exc))
    return values, True


def _parse_positive_int(raw: str, key: str, source: str) -> int:
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise ConfigError(
            "配置项 %s 不是整数: %r（来源: %s）" % (key, raw, source)
        )
    if value < 1:
        raise ConfigError(
            "配置项 %s 必须 >= 1: %d（来源: %s）" % (key, value, source)
        )
    return value


def load_config(cli_overrides: Optional[Dict[str, Optional[str]]] = None) -> Config:
    """Load config respecting: defaults < config file < env < CLI."""
    raw: Dict[str, str] = dict(DEFAULTS)
    sources: Dict[str, str] = {key: "default" for key in DEFAULTS}

    config_path = _resolve_config_path()
    file_values, config_exists = _read_config_file(config_path)
    for key, value in file_values.items():
        raw[key] = value
        sources[key] = "file"

    for key, env_name in ENV_VARS.items():
        env_value = os.environ.get(env_name)
        if env_value is not None and env_value.strip() != "":
            raw[key] = env_value.strip()
            sources[key] = "env"

    if cli_overrides:
        for key, value in cli_overrides.items():
            if key in DEFAULTS and value is not None:
                raw[key] = value
                sources[key] = "cli"

    parsed: Dict[str, int] = {}
    for key in INT_KEYS:
        parsed[key] = _parse_positive_int(raw[key], key, sources[key])

    home_raw = raw["HOME"].strip()
    if not home_raw:
        raise ConfigError("配置项 HOME 不能为空（来源: %s）" % sources["HOME"])
    home = os.path.abspath(os.path.expanduser(home_raw))

    diary_raw = raw["DIARY_DIR"].strip()
    if not diary_raw:
        raise ConfigError(
            "配置项 DIARY_DIR 不能为空（来源: %s）" % sources["DIARY_DIR"]
        )
    diary_expanded = os.path.expanduser(diary_raw)
    if os.path.isabs(diary_expanded):
        diary_dir = os.path.normpath(diary_expanded)
    else:
        diary_dir = os.path.normpath(os.path.join(home, diary_expanded))

    return Config(
        home=home,
        diary_dir=diary_dir,
        max_entries_per_day=parsed["MAX_ENTRIES_PER_DAY"],
        read_days=parsed["READ_DAYS"],
        timezone=raw["TIMEZONE"].strip(),
        config_file=config_path,
        config_file_exists=config_exists,
        sources=sources,
    )


def config_to_dict(cfg: Config) -> Dict[str, object]:
    data: Dict[str, object] = {
        "config_file": cfg.config_file,
        "config_file_exists": cfg.config_file_exists,
    }
    values: Dict[str, object] = {
        "HOME": cfg.home,
        "DIARY_DIR": cfg.diary_dir,
        "MAX_ENTRIES_PER_DAY": cfg.max_entries_per_day,
        "READ_DAYS": cfg.read_days,
        "TIMEZONE": cfg.timezone,
    }
    for key in KEY_ORDER:
        data[key] = {"value": values[key], "source": cfg.sources.get(key, "default")}
    return data


# ---------------------------------------------------------------------------
# Time helpers (always injectable via now=...)
# ---------------------------------------------------------------------------

def get_timezone(name: str) -> Tuple[Optional[object], Optional[str]]:
    """Return (tzinfo, error). Empty name means system local time."""
    name = (name or "").strip()
    if not name:
        return None, None
    if ZoneInfo is None:  # pragma: no cover
        return None, "zoneinfo 不可用"
    try:
        return ZoneInfo(name), None
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        return None, str(exc) or exc.__class__.__name__


def _fake_now() -> Optional[datetime]:
    """AUTONOMY_FAKE_NOW as a datetime, or None when unset.

    The diary is a separate engine, so it reads the same replay environment
    itself instead of asking the follow-up board: one day boundary is all replay
    needs here. A bad value raises ConfigError rather than falling back to the
    real clock, which would write an entry into the wrong day and nothing would
    explain why.
    """
    raw = os.environ.get("AUTONOMY_FAKE_NOW", "").strip()
    if not raw:
        return None
    if raw.lower() == "now":
        raise ConfigError("AUTONOMY_FAKE_NOW 写成了 'now'：它表示真时钟，请给一个 ISO 时间")
    try:
        return datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ConfigError("AUTONOMY_FAKE_NOW 无法解析为 ISO 时间: %r" % raw) from exc


def resolve_now(now: Optional[datetime], tz: Optional[object]) -> datetime:
    """Return a wall-clock datetime; naive `now` is used as given."""
    if now is None:
        fake = _fake_now()
        if fake is not None:
            # A naive spec means "this wall clock in my zone", so pin it to the
            # configured timezone rather than the machine running the replay.
            if fake.tzinfo is None and tz is not None:
                return fake.replace(tzinfo=tz)
            return fake
        if tz is not None:
            return datetime.now(tz)  # type: ignore[arg-type]
        return datetime.now()
    if now.tzinfo is not None:
        if tz is not None:
            return now.astimezone(tz)  # type: ignore[arg-type]
        return now.astimezone()
    return now


def current_time(cfg: Config, now: Optional[datetime] = None) -> datetime:
    tz, _error = get_timezone(cfg.timezone)
    return resolve_now(now, tz)


def today_path(now: Optional[datetime] = None, cfg: Optional[Config] = None) -> str:
    if cfg is None:
        cfg = load_config()
    date_str = current_time(cfg, now).strftime("%Y-%m-%d")
    return os.path.join(cfg.diary_dir, date_str + ".md")


# ---------------------------------------------------------------------------
# File helpers
# ---------------------------------------------------------------------------

def _read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read()


def _count_entries(content: str) -> int:
    return sum(1 for line in content.splitlines() if line.startswith("- "))


def _display_body(content: str, date_str: str) -> str:
    """Strip the file's own '# YYYY-MM-DD' heading for read output."""
    lines = content.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    if lines and lines[0].strip() == "# " + date_str:
        lines = lines[1:]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def normalize_text(text: str) -> str:
    """Collapse input to one line: newlines become single spaces."""
    if not text:
        return ""
    parts = [part.strip() for part in text.splitlines() if part.strip()]
    return " ".join(parts).strip()


# ---------------------------------------------------------------------------
# write
# ---------------------------------------------------------------------------

def write_entry(
    text: str,
    now: Optional[datetime] = None,
    cfg: Optional[Config] = None,
) -> Dict[str, object]:
    """Append one entry to today's file. Never rewrites existing content."""
    if cfg is None:
        cfg = load_config()

    clean = normalize_text(text)
    if not clean:
        return {"ok": False, "reason": "empty"}

    dt = current_time(cfg, now)
    date_str = dt.strftime("%Y-%m-%d")
    time_str = dt.strftime("%H:%M")
    path = os.path.join(cfg.diary_dir, date_str + ".md")

    count = 0
    prefix = ""
    if os.path.exists(path):
        content = _read_text(path)
        count = _count_entries(content)
        if count >= cfg.max_entries_per_day:
            return {
                "ok": False,
                "reason": "daily_limit",
                "count": count,
                "limit": cfg.max_entries_per_day,
            }
        if not content:
            prefix = "# " + date_str + "\n\n"
        elif not content.endswith("\n"):
            prefix = "\n"
    else:
        prefix = "# " + date_str + "\n\n"

    os.makedirs(cfg.diary_dir, exist_ok=True)
    line = "- %s %s\n" % (time_str, clean)
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(prefix + line)

    return {
        "ok": True,
        "date": date_str,
        "path": path,
        "count": count + 1,
        "limit": cfg.max_entries_per_day,
    }


# ---------------------------------------------------------------------------
# read
# ---------------------------------------------------------------------------

def read_recent(
    days: Optional[int] = None,
    now: Optional[datetime] = None,
    cfg: Optional[Config] = None,
) -> str:
    """Render the last N days (old -> new) with '## YYYY-MM-DD' headings."""
    if cfg is None:
        cfg = load_config()
    if days is None:
        days = cfg.read_days
    if days < 1:
        raise ValueError("days 必须 >= 1")

    today = current_time(cfg, now).date()
    sections: List[str] = []
    for offset in range(days - 1, -1, -1):
        day = today - timedelta(days=offset)
        date_str = day.strftime("%Y-%m-%d")
        path = os.path.join(cfg.diary_dir, date_str + ".md")
        if not os.path.isfile(path):
            continue
        body = _display_body(_read_text(path), date_str)
        if not body:
            continue
        sections.append("## %s\n\n%s" % (date_str, body))

    if not sections:
        return "最近 %d 天没有日记。" % days
    return "\n\n".join(sections)


# ---------------------------------------------------------------------------
# search
# ---------------------------------------------------------------------------

def search_entries(
    query: str,
    limit: int = 20,
    now: Optional[datetime] = None,
    cfg: Optional[Config] = None,
) -> str:
    """Plain substring search over entry text, newest first."""
    del now  # search is independent of the clock; accepted for API symmetry
    if cfg is None:
        cfg = load_config()
    if not query or not query.strip():
        raise ValueError("query 不能为空")
    if limit < 0:
        raise ValueError("limit 必须 >= 0")

    names: List[str] = []
    if os.path.isdir(cfg.diary_dir):
        for name in os.listdir(cfg.diary_dir):
            if DAY_FILE_RE.match(name):
                names.append(name)
    names.sort(reverse=True)

    matches: List[Tuple[str, str, str]] = []
    for name in names:
        date_str = name[:-3]
        content = _read_text(os.path.join(cfg.diary_dir, name))
        for raw_line in reversed(content.splitlines()):
            match = ENTRY_RE.match(raw_line)
            if not match:
                continue
            time_str = match.group(1)
            entry_text = match.group(2) or ""
            if query in entry_text:
                matches.append((date_str, time_str, entry_text))

    shown = matches[:limit]
    lines = ["%s  %s  %s" % (d, t, txt) for d, t, txt in shown]
    remaining = len(matches) - len(shown)
    if remaining > 0:
        lines.append("（还有 %d 条）" % remaining)
    if not lines:
        return "没有找到包含「%s」的日记。" % query
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------

def _check(ok: bool, detail: str, status: Optional[str] = None) -> Dict[str, object]:
    if status is None:
        status = "ok" if ok else "failed"
    return {"ok": ok, "status": status, "detail": detail}


def doctor(
    now: Optional[datetime] = None,
    cfg: Optional[Config] = None,
) -> Dict[str, object]:
    """Run read-only self checks. Returns a JSON-ready dict."""
    if cfg is None:
        cfg = load_config()
    checks: Dict[str, Dict[str, object]] = {}

    # 1. HOME exists and is writable
    if not os.path.isdir(cfg.home):
        checks["home"] = _check(False, "HOME 不存在或不是目录: %s" % cfg.home)
    elif not os.access(cfg.home, os.W_OK):
        checks["home"] = _check(False, "HOME 不可写: %s" % cfg.home)
    else:
        checks["home"] = _check(True, "%s 存在且可写" % cfg.home)

    # 2. DIARY_DIR exists and is writable (never create it here)
    if not os.path.exists(cfg.diary_dir):
        checks["diary_dir"] = _check(
            False, "DIARY_DIR 不存在: %s（留给 install 创建）" % cfg.diary_dir
        )
    elif not os.path.isdir(cfg.diary_dir):
        checks["diary_dir"] = _check(
            False, "DIARY_DIR 不是目录: %s" % cfg.diary_dir
        )
    elif not os.access(cfg.diary_dir, os.W_OK):
        checks["diary_dir"] = _check(
            False, "DIARY_DIR 不可写: %s" % cfg.diary_dir
        )
    else:
        checks["diary_dir"] = _check(True, "%s 存在且可写" % cfg.diary_dir)

    # 3. TIMEZONE can be resolved
    tz, tz_error = get_timezone(cfg.timezone)
    if not cfg.timezone:
        checks["timezone"] = _check(True, "未配置，使用系统本地时区")
    elif tz is None:
        checks["timezone"] = _check(
            False,
            "无法解析时区 %r，将退回本地时间（%s）" % (cfg.timezone, tz_error),
        )
    else:
        checks["timezone"] = _check(True, "使用 %s" % cfg.timezone)

    # 4. Today's entry count / limit
    try:
        dt = resolve_now(now, tz)
        date_str = dt.strftime("%Y-%m-%d")
        path = os.path.join(cfg.diary_dir, date_str + ".md")
        count = _count_entries(_read_text(path)) if os.path.isfile(path) else 0
        suffix = "，已达上限" if count >= cfg.max_entries_per_day else ""
        checks["today"] = _check(
            True,
            "%s：%d/%d 条%s" % (date_str, count, cfg.max_entries_per_day, suffix),
        )
    except OSError as exc:
        checks["today"] = _check(False, "读取今日文件失败: %s" % exc)

    overall = all(bool(item.get("ok")) for item in checks.values())
    return {"ok": overall, "checks": checks}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _configure_stdio() -> None:
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("需要正整数: %r" % value)
    if number < 1:
        raise argparse.ArgumentTypeError("需要正整数: %r" % value)
    return number


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--home", dest="opt_home", default=None,
                        help="覆盖 HOME")
    common.add_argument("--diary-dir", dest="opt_diary_dir", default=None,
                        help="覆盖 DIARY_DIR")
    common.add_argument("--max-entries-per-day", dest="opt_max_entries", default=None,
                        help="覆盖 MAX_ENTRIES_PER_DAY")
    common.add_argument("--read-days", dest="opt_read_days", default=None,
                        help="覆盖 READ_DAYS")
    common.add_argument("--timezone", dest="opt_timezone", default=None,
                        help="覆盖 TIMEZONE")

    parser = argparse.ArgumentParser(
        prog="diary.py",
        description="bubu-diary：一天一个 markdown 文件的 append-only 日记引擎",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    read_parser = subparsers.add_parser("read", parents=[common],
                                        help="读最近 N 天")
    read_parser.add_argument("--days", dest="opt_read_days", type=_positive_int,
                             default=None, help="读最近几天（默认 READ_DAYS）")

    write_parser = subparsers.add_parser("write", parents=[common],
                                         help="追加一条（不给 --text 时读 stdin）")
    write_parser.add_argument("--text", default=None, help="条目文本")

    search_parser = subparsers.add_parser("search", parents=[common],
                                          help="从新到旧搜索")
    search_parser.add_argument("query", help="纯子串查询")
    search_parser.add_argument("--limit", type=_positive_int, default=20,
                               help="最多显示多少条（默认 20）")

    subparsers.add_parser("today", parents=[common], help="打印今天的文件路径")
    subparsers.add_parser("config", parents=[common], help="打印解析后的配置")
    subparsers.add_parser("doctor", parents=[common], help="自检")

    return parser


def _cli_overrides(args: argparse.Namespace) -> Dict[str, Optional[str]]:
    return {
        "HOME": args.opt_home,
        "DIARY_DIR": args.opt_diary_dir,
        "MAX_ENTRIES_PER_DAY": args.opt_max_entries,
        "READ_DAYS": args.opt_read_days,
        "TIMEZONE": args.opt_timezone,
    }


def main(argv: Optional[List[str]] = None) -> int:
    _configure_stdio()
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        cfg = load_config(_cli_overrides(args))
    except ConfigError as exc:
        print("配置错误: %s" % exc, file=sys.stderr)
        return 2

    if args.command == "write":
        if args.text is not None:
            text = args.text
        else:
            text = sys.stdin.read()
        result = write_entry(text, cfg=cfg)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    if args.command == "read":
        print(read_recent(days=cfg.read_days, cfg=cfg))
        return 0

    if args.command == "search":
        try:
            print(search_entries(args.query, limit=args.limit, cfg=cfg))
        except ValueError as exc:
            print("错误: %s" % exc, file=sys.stderr)
            return 2
        return 0

    if args.command == "today":
        print(today_path(cfg=cfg))
        return 0

    if args.command == "config":
        print(json.dumps(config_to_dict(cfg), ensure_ascii=False, indent=2))
        return 0

    if args.command == "doctor":
        report = doctor(cfg=cfg)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report.get("ok") else 1

    parser.error("未知命令: %s" % args.command)
    return 2


if __name__ == "__main__":
    sys.exit(main())
