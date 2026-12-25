#!/usr/bin/env python3
"""复制到 ~/.hermes/scripts/ 的包装：输出 digest JSON + FOLLOWUPS_CLI + review.md。"""
import json
import os
import subprocess
import sys
from pathlib import Path


def find_plugin_dir() -> Path | None:
    home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
    cand = home / "plugins" / "hermes-autonomous"
    if (cand / "scripts" / "followups.py").is_file():
        return cand
    fallback = Path(__file__).resolve().parent.parent
    if (fallback / "scripts" / "followups.py").is_file():
        return fallback
    return None


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    pdir = find_plugin_dir()
    if pdir is None:
        print('{"ok": false, "error": "hermes-autonomous plugin dir not found"}')
        print("\nFOLLOWUPS_CLI = python3 (unknown)")
        return 1
    target = pdir / "scripts" / "followups.py"
    try:
        proc = subprocess.run([sys.executable, str(target), "digest"], capture_output=True,
                              text=True, encoding="utf-8", timeout=60, env=os.environ.copy())
        out = (proc.stdout or "").strip()
        if not out:
            out = '{"ok": false, "error": "empty digest output"}'
    except Exception as e:
        out = '{"ok": false, "error": "digest wrapper failed"}'
    rules_path = pdir / "prompts" / "review.md"
    rules = rules_path.read_text(encoding="utf-8") if rules_path.is_file() else "(review.md missing)"
    home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
    settings_file = home / "plugin-data" / "hermes-autonomous" / "settings.json"
    try:
        s = json.loads(settings_file.read_text(encoding="utf-8")) if settings_file.is_file() else {}
        if not isinstance(s, dict):
            s = {}
    except Exception:
        s = {}
    rules = (rules.replace("{{ASSISTANT_NAME}}", str(s.get("assistant_name") or "助手"))
                  .replace("{{OWNER_NAME}}", str(s.get("owner_name") or "主人")))
    cli_line = f'FOLLOWUPS_CLI = python3 "{(pdir / "scripts" / "followups.py").as_posix()}"'
    print(out)
    print(f"\n{cli_line}\n\n--- REVIEW RULES (already included below; do not read any files) ---\n{rules}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
