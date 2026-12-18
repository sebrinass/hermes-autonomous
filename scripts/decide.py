#!/usr/bin/env python3
"""Offline decider: feed a scenario, get the follow-up judgment.

Deterministic gates (night / cooldown / due / caps) live here in code; the
judgement itself is one LLM call with no tools. This is the same rubric the
cron review uses, extracted so scenarios can be evaluated without touching the
live board.

    python3 scripts/decide.py --scenario scenarios/example.json
    python3 scripts/decide.py --scenario s.json --json     # raw result only
    python3 scripts/decide.py --scenario s.json --expect   # score it against the
                                                          # scenario's expect field
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

def local_tz():
    name = os.environ.get("AUTONOMY_TZ") or ""
    if not name:
        try:
            p = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")) / \
                "plugin-data" / "hermes-autonomous" / "settings.json"
            name = json.loads(p.read_text(encoding="utf-8")).get("timezone") or ""
        except Exception:
            name = ""
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(str(name))
        except Exception:
            pass
    return datetime.now().astimezone().tzinfo or timezone.utc
ROOT = Path(__file__).resolve().parent.parent
CHAT = shutil.which("hermes")

# What a scenario may declare about the run. Anything else is a typo in the file:
# --expect would compare against it and fail for the wrong reason.
EXPECT_VALUES = ("send", "silent")


def parse_now(s: str | None) -> datetime:
    if not s:
        return datetime.now(tz=local_tz())
    if s.lower() == "now":
        return datetime.now(tz=local_tz())
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=local_tz())


def parse_when(s: str, now: datetime) -> datetime:
    s = (s or "").strip()
    m = re.fullmatch(r"\+(\d+)([hmd])", s)
    if m:
        n = int(m.group(1))
        unit = {"h": "hours", "m": "minutes", "d": "days"}[m.group(2)]
        return now + timedelta(**{unit: n})
    if s.lower() == "now":
        return now
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=local_tz())


def build_prompt(scenario: dict, now: datetime) -> str:
    rubric = (ROOT / "prompts/decide.md").read_text(encoding="utf-8")
    lines = [rubric, "", "## Scenario", "", f"Now: {now.isoformat(timespec='minutes')}", ""]
    chat = str(scenario.get("chat_type") or "dm")
    if chat != "dm":
        note = ("include_groups is on: several people may have written these lines"
                if scenario.get("include_groups") else
                "include_groups is off, so a group line is not the owner's own message")
        lines += [f"Channel: {chat} — {note}", ""]
    lines.append("### Conversation")
    for m in scenario.get("history", []):
        role = "owner" if m.get("role") == "user" else "assistant"
        lines.append(f"- [{m.get('t','')}] {role}: {m.get('text','').strip()}")
    lines.append("")
    lines.append("### Current follow-ups")
    fs = scenario.get("followups", [])
    if not fs:
        lines.append("(none)")
    for f in fs:
        lines.append(
            f"- id={f.get('id')} why={f.get('why')} subject={f.get('subject')} "
            f"quote={f.get('quote','')!r} revisit_at={f.get('revisit_at')} "
            f"sent_at={f.get('sent_at')} checks={f.get('checks',0)}"
        )
    lines.append("")
    lines.append("Now output the JSON:")
    return "\n".join(lines)


def call_llm(prompt: str, model: str = "") -> str:
    # -z prints only the final response text (no banner, no prompt echo)
    cmd = [CHAT, "-z", prompt, "-t", ""]
    if model:
        cmd += ["-m", model]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300,
                          cwd=str(Path.home()))
    if proc.returncode != 0 and not proc.stdout.strip():
        raise RuntimeError((proc.stderr or f"exit {proc.returncode}")[-2000:])
    return proc.stdout


def extract_json(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < 0:
        raise ValueError(f"no JSON in output: {text[:300]}")
    return json.loads(text[start:end + 1])


def apply_gates(result: dict, scenario: dict, now: datetime) -> dict:
    """Code-enforced caps: night, cooldown, <=3 items, <=6 lines."""
    night = now.hour < 8 or now.hour >= 23
    last_send = scenario.get("last_send_at")
    cooling = False
    if last_send:
        cooling = (now - parse_when(last_send, now)).total_seconds() < 90 * 60

    gates = {"night": night, "cooldown": cooling}
    msg = result.get("message")
    if msg and (night or cooling):
        result.setdefault("silent_actions", []).append(
            f"message blocked by gate ({'night' if night else 'cooldown'}): {msg[:60]}…")
        result["message"] = None
        msg = None
    if msg:
        blocks = [b for b in re.split(r"\n(?=\S{0,2}?\S*[：:])", msg.strip()) if b.strip()]
        out = "\n".join(blocks[:3]) if len(blocks) > 3 else msg
        if len(blocks) > 3:
            gates["trimmed_to_3_items"] = True
        lines = out.splitlines()
        if len(lines) > 6:
            out = "\n".join(lines[:6])
            gates["trimmed_to_6_lines"] = True
        result["message"] = out
    gates["sent"] = bool(result.get("message"))
    result["gates"] = gates
    return result


def declared_expect(scenario: dict) -> str:
    """The scenario's own answer, normalised — "" when it declares none.

    One place for the normalising so the verdict and the validation cannot drift."""
    return str(scenario.get("expect") or "").strip().lower()


def expect_reason(result: dict) -> str:
    """One line on why the decider came out the way it did.

    The model puts its reasoning in silent_actions and decisions; a message the
    code gates threw away sits in neither, so fall back to the gates themselves."""
    for s in result.get("silent_actions") or []:
        return str(s)
    for d in result.get("decisions") or []:
        if d.get("reason"):
            return f"#{d.get('id')} {d.get('action')}: {d['reason']}"
    gates = result.get("gates") or {}
    if gates.get("night"):
        return "night gate: nothing goes out between 23:00 and 08:00"
    if gates.get("cooldown"):
        return "cooldown gate: under 90 minutes since the last send"
    return "no reason recorded"


def expect_line(expect: str, actual: str) -> tuple[str, bool]:
    """The ``--expect`` line and whether it passed.

    ``actual`` is whether a message was left standing after the code gates — the
    same thing the live cron would deliver."""
    ok = expect == actual
    line = f"Expect: {expect:<6}   Actual: {actual:<6}   {'PASS' if ok else 'FAIL'}"
    return line, ok


def score_expect_run(result: dict, scenario: dict, name: str, json_out: bool = False) -> int:
    """Print the ``--expect`` verdict and return the exit code.

    0 when the scenario declares what it expects and the run matches (or declares
    nothing at all), 1 on a mismatch, 2 when the declared value is not one we
    understand — so a typo cannot read as a green run."""
    expect = declared_expect(scenario)
    if not expect:
        print("no expect field in this scenario", file=sys.stderr if json_out else sys.stdout)
        return 0
    if expect not in EXPECT_VALUES:
        print(f"{name}: unknown expect value {expect!r}, use one of "
              f"{', '.join(EXPECT_VALUES)}", file=sys.stderr)
        return 2
    actual = "send" if result.get("message") else "silent"
    line, ok = expect_line(expect, actual)
    if not ok:
        line += f"\nReason: {expect_reason(result)}"
    if json_out:
        # stdout stays valid JSON for piping; the verdict goes the other way.
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print(line, file=sys.stderr)
    else:
        print(line)
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", required=True)
    ap.add_argument("--model", default="")
    ap.add_argument("--json", action="store_true", help="raw JSON result only")
    ap.add_argument("--expect", action="store_true",
                   help="score the run against the scenario's expect field")
    args = ap.parse_args()

    if not CHAT:
        print(json.dumps({"error": "hermes not found on PATH"}), file=sys.stderr)
        return 2

    scenario = json.loads(Path(args.scenario).read_text(encoding="utf-8"))
    now = parse_now(scenario.get("now"))
    prompt = build_prompt(scenario, now)

    try:
        raw = call_llm(prompt, args.model)
        result = extract_json(raw)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        # A run that could not happen is not a FAIL; keep the codes apart.
        return 3 if args.expect else 1

    result = apply_gates(result, scenario, now)

    if args.expect:
        return score_expect_run(result, scenario, Path(args.scenario).name, args.json)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    print(f"New follow-ups: {len(result.get('new_followups') or [])}")
    for f in result.get("new_followups") or []:
        print(f"  + [{f.get('why')}] {f.get('subject')} → {f.get('revisit_at')}")
    print("Decisions:")
    for d in result.get("decisions") or []:
        print(f"  #{d.get('id')} {d.get('action'):<10} {d.get('reason','')}")
    print("Silent actions: " + ("; ".join(result.get("silent_actions") or []) or "none"))
    print("\nMessage:\n" + (result.get("message") or "(none — stayed silent)"))
    print(f"\nGates: {result.get('gates')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())