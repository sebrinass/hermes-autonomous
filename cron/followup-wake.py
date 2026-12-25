#!/usr/bin/env python3
"""复制到 ~/.hermes/scripts/ 的唤醒包装：跑 scripts/wake.py，异常时 print('quiet')。"""
import os
import subprocess
import sys
from pathlib import Path


def find_wake() -> Path | None:
    home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
    cand = home / "plugins" / "hermes-autonomous" / "scripts" / "wake.py"
    if cand.is_file():
        return cand
    fallback = Path(__file__).resolve().parent.parent / "scripts" / "wake.py"
    return fallback if fallback.is_file() else None


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    script = find_wake()
    if script is None:
        print("quiet")
        return 0
    try:
        proc = subprocess.run([sys.executable, str(script)], capture_output=True,
                              text=True, encoding="utf-8", timeout=30, env=os.environ.copy())
        line = (proc.stdout or "").strip().splitlines()
        print(line[0].strip() if line else "quiet")
    except Exception:
        print("quiet")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
