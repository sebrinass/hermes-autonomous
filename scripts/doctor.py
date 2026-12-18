#!/usr/bin/env python3
"""A health check for the follow-up install: settings, and the cron job it owns.

Reports that the owner id and the DM target are set, that a cron job runs the
review every 15 minutes, that the review prompt and the helper scripts are where
the job points at, and how the job delivers its (normally [SILENT]) replies. With
--fix it edits a job in place; it never creates, removes or recreates one.

Upgrades have no post-update hook, so old installs keep whatever cron job the
README of the day told them to create. doctor finds that job and, with --fix,
edits it in place.

Free of ``followups``, following ``silence.py`` and ``shadow.py``: followups.py
imports this file, so anything in here may not drag the whole board in. What
doctor needs from the board is passed to ``run()`` instead — the settings, the
owner identities, the silence in force, the shadow switch, the board's path —
because reading settings, reading the board and formatting a time all live in
followups.py, and doctor's only job is to judge what it is given. Stdlib only.

Two helpers here are also called by followups.py: ``hermes_run`` (the ``hermes``
subprocess, used for ``send`` as well as ``cron``) and ``last_line`` (the one
line of an error worth printing). They are public rather than duplicated, so the
subprocess details live in one file.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
WAKE_SCRIPT = "followup-wake.py"
DIGEST_SCRIPT = "followup-digest.py"
JOB_NAMES = ("proactive follow-ups", "主动跟进")
FIX_ARGS = ("--monitor-script", WAKE_SCRIPT, "--deliver", "local",
            "--failure-deliver", "origin")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")

# Warnings that describe a state the owner chose rather than a fault. They are
# printed and named, but they never turn doctor's "ok" off: shadow mode is how an
# install is tested, and doctor must still read healthy while it is on.
NON_BLOCKING = frozenset({"settings.shadow"})


def _hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))


def hermes_run(*args: str, timeout: float = 30, stdin: str | None = None) -> tuple[int, str, str]:
    """(returncode, stdout, stderr); 127 = no hermes on PATH, 124 = timed out.
    An argv list, never a shell: message bodies go in on ``stdin``.

    Public rather than private because followups.py calls it for ``hermes send``
    too, and it must not be duplicated in the two files."""
    exe = shutil.which("hermes")
    if not exe:
        return 127, "", "hermes not found on PATH"
    try:
        p = subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout,
                           input=stdin if stdin is not None else "")
    except subprocess.TimeoutExpired:
        return 124, "", f"hermes {' '.join(args)} timed out"
    except OSError as e:
        return 126, "", f"{type(e).__name__}: {e}"
    return p.returncode, p.stdout or "", p.stderr or ""


def last_line(*texts: str) -> str:
    for t in texts:
        lines = [l for l in (t or "").strip().splitlines() if l.strip()]
        if lines:
            return lines[-1].strip()
    return ""


def _parse_cron_text(out: str) -> list[dict]:
    """Best effort over the human `hermes cron list` output: a job header line
    `<id> [state]` followed by indented `Key: value` lines."""
    jobs: list[dict] = []
    for raw in _ANSI.sub("", out).splitlines():
        head = re.match(r"^\s*([A-Za-z0-9_.-]{4,})\s+\[[^\]]*\]", raw)
        if head:
            jobs.append({"id": head.group(1)})
            continue
        kv = re.match(r"^\s+([A-Za-z][A-Za-z _-]*?)\s*:\s+(.*\S)\s*$", raw)
        if kv and jobs:
            jobs[-1][re.sub(r"[\s-]+", "_", kv.group(1).strip().lower())] = kv.group(2)
    return jobs


def _list_cron_jobs() -> tuple[list[dict] | None, str]:
    """(jobs, error). Reads Hermes' own job store first: it is the source the CLI
    renders, it carries the real field names, and it includes disabled jobs. The
    CLI is only a fallback for stores we cannot read."""
    store = _hermes_home() / "cron" / "jobs.json"
    try:
        doc = json.loads(store.read_text(encoding="utf-8"))
        jobs = doc.get("jobs") if isinstance(doc, dict) else doc
        if isinstance(jobs, dict):
            jobs = list(jobs.values())
        if isinstance(jobs, list):
            return [j for j in jobs if isinstance(j, dict)], ""
    except (OSError, ValueError):
        pass
    rc, out, err = hermes_run("cron", "list", "--json")
    if rc == 127:
        return None, err
    if rc == 0:
        try:
            doc = json.loads(out)
        except ValueError:
            doc = None
        jobs = doc.get("jobs") if isinstance(doc, dict) else doc
        if isinstance(jobs, list):
            return [j for j in jobs if isinstance(j, dict)], ""
    rc, out, err = hermes_run("cron", "list")
    if rc != 0:
        return None, last_line(err, out) or f"hermes cron list exited {rc}"
    return _parse_cron_text(out), ""


def _norm_job(j: dict) -> dict:
    def g(*keys):
        for k in keys:
            v = j.get(k)
            if v not in (None, "", [], {}):
                return v
        return None

    def s(v) -> str:
        if isinstance(v, list):
            return ",".join(str(x) for x in v)
        return "" if v is None else str(v)

    return {
        "id": s(g("id", "job_id")),
        "name": s(g("name")),
        "prompt": s(g("prompt")),
        "script": s(g("script")),
        "monitor_script": s(g("monitor_script", "monitor", "monitorScript")),
        "deliver": s(g("deliver", "delivery")),
        "failure_deliver": s(g("failure_deliver", "failureDeliver")),
    }


def _is_ours(job: dict) -> bool:
    name = job["name"].lower()
    return ("prompts/review.md" in job["prompt"]
            or Path(job["script"]).name == DIGEST_SCRIPT
            or any(n in name for n in JOB_NAMES))


def _cmd(argv) -> str:
    return " ".join(shlex.quote(a) for a in argv)


def _create_commands(hermes_home: Path | str | None = None,
                     plugin_root: Path | str | None = None) -> list[str]:
    """The two commands that build the job from scratch: copy the helpers into
    $HERMES_HOME/scripts/, then create it. They take the two dirs they name as
    arguments rather than reading them, so doctor stays free of followups; both
    fall back to the same defaults followups.py used to read itself."""
    scripts = Path(hermes_home or _hermes_home()) / "scripts"
    root = Path(plugin_root or PLUGIN_DIR)
    # The prompt is positional on `hermes cron create`; --prompt is not a flag.
    return [
        f"mkdir -p {shlex.quote(str(scripts))} && cp {shlex.quote(str(root / 'cron'))}/*.py "
        f"{shlex.quote(str(scripts))}/",
        _cmd(["hermes", "cron", "create", "*/15 * * * *",
              f"Read {root / 'prompts' / 'review.md'} and follow it",
              "--name", JOB_NAMES[0], "--monitor-script", WAKE_SCRIPT,
              "--script", DIGEST_SCRIPT, "--deliver", "local",
              "--failure-deliver", "origin"]),
    ]


def _settings_checks(settings: dict, owner_ids: Callable[[], list[str]]) -> list[dict]:
    """Whether the install knows who it belongs to and where a DM may go.

    ``owner_ids`` is a resolver, called only in the branch where the id is set:
    resolving the owner of an unconfigured install raises, and the missing id is
    what doctor has to report instead."""
    out: list[dict] = []

    def check(name: str, status: str, detail: str) -> dict:
        c = {"name": name, "status": status, "detail": detail, "fixed": False}
        out.append(c)
        return c

    for key, env in (("owner_id", "AUTONOMY_OWNER_ID"), ("dm_target", "AUTONOMY_DM_TARGET")):
        if os.environ.get(env) or settings.get(key):
            detail = "set"
            if key == "owner_id":
                n = len(owner_ids())
                if n > 1:
                    detail += f" ({n} identities)"
            check(f"settings.{key}", "OK",
                   detail + (f" (from {env})" if os.environ.get(env) else ""))
        else:
            check(f"settings.{key}", "FAIL",
                   f"missing: run followups.py setup --{key.replace('_', '-')} …")
    defaults = {"timezone": "system local time", "include_groups": "false (DMs only)",
                "dev_log": "false (runs reply [SILENT])"}
    for key, default in defaults.items():
        if key in settings:
            check(f"settings.{key}", "OK", str(settings[key]))
        else:
            check(f"settings.{key}", "OK", f"not set, using default: {default}")
    return out


def _shadow_check(shadow: bool, plugin_root) -> tuple[dict, list[str]]:
    """The settings.shadow check, and when it is on the command that would end it.

    Being in shadow is a deliberate state the owner set, not a fault, so --fix
    leaves it alone and only names the command that would turn it off."""
    if not shadow:
        return {"name": "settings.shadow", "status": "OK",
                "detail": "false", "fixed": False}, []
    return ({"name": "settings.shadow", "status": "WARN",
             "detail": "shadow mode: nothing is delivered; messages go to outbox/",
             "fixed": False},
            [f"python3 {shlex.quote(str(Path(plugin_root) / 'scripts' / 'followups.py'))} "
             "setup --no-shadow"])


def _cron_checks(raw, err: str, hermes_home, plugin_root) -> tuple[list[dict], list[dict], list[str]]:
    """Is there exactly one job that owns the review? Returns (jobs, checks,
    suggestions). The jobs are what doctor then checks individually, so the store
    (or the CLI) is read once and the two passes cannot disagree."""
    out: list[dict] = []
    suggest: list[str] = []

    def check(name: str, status: str, detail: str) -> dict:
        c = {"name": name, "status": status, "detail": detail, "fixed": False}
        out.append(c)
        return c

    if raw is None:
        check("cron", "FAIL", f"cannot list cron jobs: {err}")
        return [], out, suggest
    jobs = [j for j in (_norm_job(r) for r in raw) if _is_ours(j)]
    if not jobs:
        check("cron", "WARN", "no follow-up cron job found: nothing will ever run. Create it with "
                              "the commands below")
        suggest += _create_commands(hermes_home, plugin_root)
    elif len(jobs) > 1:
        check("cron", "WARN", f"{len(jobs)} follow-up jobs found ({', '.join(j['id'] for j in jobs)}): "
                              "the review runs once per job. Remove the extras with "
                              "hermes cron remove <id>")
    else:
        check("cron", "OK", f"job {jobs[0]['id']} ({jobs[0]['name'] or 'unnamed'})")
    return jobs, out, suggest


def _job_wiring(job: dict, checks: list[dict]) -> list[dict]:
    """A job's own wiring: is it woken only when there is something, and does it
    stay quiet? Appends the two checks, in the order doctor prints them, and
    returns the ones that are not OK — the ones --fix would repair."""
    jid = job["id"] or "?"
    broken: list[dict] = []

    def check(name: str, status: str, detail: str) -> dict:
        c = {"name": name, "status": status, "detail": detail, "fixed": False}
        checks.append(c)
        return c

    if job["monitor_script"]:
        check(f"job {jid}: monitor_script", "OK", job["monitor_script"])
    else:
        broken.append(check(f"job {jid}: monitor_script", "WARN",
                             "no monitor script: the agent runs unconditionally every 15 minutes"))
    deliver = job["deliver"].strip().lower()
    if deliver == "local":
        check(f"job {jid}: deliver", "OK", "local")
    elif not deliver:
        check(f"job {jid}: deliver", "OK", "not reported by hermes; its default applies")
    else:
        broken.append(check(f"job {jid}: deliver", "WARN",
                             f"deliver={job['deliver']}: every normal run posts its final reply to "
                             "that chat; use local"))
    return broken


def _job_checks(jobs: list[dict], *, fix: bool, hermes_home, plugin_root) -> tuple[list[dict], list[str]]:
    """One pass over the jobs this plugin owns: is each pointed at something that
    exists, and delivering quietly? Returns (checks, suggestions)."""
    checks: list[dict] = []
    suggest: list[str] = []
    scripts = Path(hermes_home) / "scripts"
    for job in jobs:
        jid = job["id"] or "?"

        def check(name: str, status: str, detail: str) -> dict:
            c = {"name": name, "status": status, "detail": detail, "fixed": False}
            checks.append(c)
            return c

        broken = _job_wiring(job, checks)
        for field in ("script", "monitor_script"):
            val = job[field]
            if not val:
                continue
            path = Path(val).expanduser()
            path = path if path.is_absolute() else scripts / path
            if path.exists():
                check(f"job {jid}: {field} file", "OK", str(path))
            else:
                check(f"job {jid}: {field} file", "FAIL",
                      f"{path} does not exist: the job fails every run. Copy the helpers back")
                suggest.append(_create_commands(hermes_home, plugin_root)[0])
        if not broken:
            continue
        edit = ["hermes", "cron", "edit", jid, *FIX_ARGS]
        # Pointing the job at a monitor script that is not there would make every
        # run fail (and --failure-deliver origin would then post that every 15 min).
        wake_ok = (scripts / WAKE_SCRIPT).exists()
        # Editing happens only for a named job whose monitor script is in place;
        # anything else gets the command to run by hand instead.
        should_edit = fix and bool(job["id"]) and wake_ok
        if not should_edit:
            if not wake_ok:
                suggest.append(_create_commands(hermes_home, plugin_root)[0])
            suggest.append(_cmd(edit))
            continue
        rc, out, err = hermes_run(*edit[1:])
        for c in broken:
            c["fixed"] = rc == 0
            c["detail"] += (f" — fixed: {_cmd(edit)}" if rc == 0 else
                            f" — fix failed ({last_line(err, out) or f'exit {rc}'}): {_cmd(edit)}")
        if rc != 0:
            suggest.append(_cmd(edit))
    return checks, suggest


def run(*, fix: bool, settings: dict, owner_ids: Callable[[], list[str]],
        silence_text: str, shadow: bool, db_path: Path | str,
        plugin_root: Path | str) -> dict:
    """Run every check and return the report followups prints.

    ``fix`` edits the cron jobs in place. ``settings``, ``silence_text`` and
    ``shadow`` are what followups.py already knows; doctor judges them instead of
    reading them, so it can be pointed at a board without importing the code that
    owns the board. ``silence_text`` is the one line the silence deserves,
    formatted by the caller, because formatting a time is the caller's timezone.
    ``owner_ids`` is a resolver rather than a value, and doctor calls it only once
    the owner_id check has passed: resolving the owner of an unconfigured install
    raises, and that is what the check exists to report. ``db_path`` is the board it
    would open; doctor never does, and keeps the argument so the call site passes
    the same values for every command. ``plugin_root`` is the plugin's top dir, for
    the install commands.
    """
    home = _hermes_home()
    checks: list[dict] = []
    suggest: list[str] = []
    # Names of the WARNs this run emitted that must not fail the run (see NON_BLOCKING).
    non_blocking: set[str] = set()

    checks += _settings_checks(settings, owner_ids)

    # silence: always OK. It is a decision in force, not a broken setting — the only
    # thing worth saying is when it ends and who set it. The reason is left out on
    # purpose: it is free text, and doctor's output stays a fixed shape.
    checks.append({"name": "silence", "status": "OK",
                   "detail": silence_text, "fixed": False})

    # settings.shadow: a WARN, and the only one that never counts against ok. Being
    # in shadow is a deliberate state the owner set (test container), not a fault,
    # so --fix leaves it alone and only names the command that would end it. The
    # name goes into non_blocking, which the ok computation below skips: the "not
    # ok" exit code stays honest about real faults while the warning stays visible.
    c, shadow_suggest = _shadow_check(shadow, plugin_root)
    checks.append(c)
    if c["status"] != "OK":
        non_blocking.add(c["name"])
    suggest += shadow_suggest

    # b. the cron job(s) this plugin owns, then c. each of them
    raw, err = _list_cron_jobs()
    jobs, cron_checks, cron_suggest = _cron_checks(raw, err, home, plugin_root)
    checks += cron_checks
    suggest += cron_suggest
    job_checks, job_suggest = _job_checks(jobs, fix=fix, hermes_home=home,
                                          plugin_root=plugin_root)
    checks += job_checks
    suggest += job_suggest

    # A WARN in NON_BLOCKING names a state the owner turned on (shadow), not a fault:
    # it is reported, but it must not fail the run while the install is otherwise
    # healthy. Everything else keeps the old rule: OK, or WARN that --fix repaired.
    ok = all(c["status"] == "OK" or c["fixed"]
             or (c["status"] == "WARN" and c["name"] in non_blocking)
             for c in checks)
    return {"ok": ok, "checks": checks, "jobs": jobs,
            "suggested_commands": list(dict.fromkeys(suggest))}