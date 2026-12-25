#!/usr/bin/env python3
"""Narrow the follow-up cron job's enabled_toolsets to ["terminal", "web"]."""
import argparse
import contextlib
import io
import json
import os
import sys
from pathlib import Path

TOOLSETS = ["terminal", "web"]


def _as_job_list(raw) -> list:
    if isinstance(raw, list):
        return [j for j in raw if isinstance(j, dict)]
    if isinstance(raw, dict):
        jobs = raw.get("jobs")
        if isinstance(jobs, list):
            return [j for j in jobs if isinstance(j, dict)]
        if isinstance(jobs, dict):
            return [v for v in jobs.values() if isinstance(v, dict)]
        return [v for v in raw.values() if isinstance(v, dict)]
    return []


def _is_target(j: dict) -> bool:
    return (j.get("script") == "followup-digest.py"
            or j.get("monitor_script") == "followup-wake.py"
            or str(j.get("name") or "").lower() == "proactive follow-ups")


def _resolve_job_id(cj, explicit):
    if explicit:
        return explicit, None
    loader = getattr(cj, "load_jobs", None) or getattr(cj, "get_jobs", None)
    if not callable(loader):
        return None, "load_jobs/get_jobs unavailable; pass --job-id explicitly"
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            raw = loader()
    except Exception as e:
        return None, f"loading jobs failed: {type(e).__name__}: {e}"
    matches = [j for j in _as_job_list(raw) if _is_target(j)]
    ids = list(dict.fromkeys(str(j.get("id") or j.get("job_id") or "").strip() for j in matches))
    ids = [x for x in ids if x]
    if len(matches) != 1 or len(ids) != 1:
        return None, (f"expected exactly 1 matching follow-up cron job, found {len(matches)}; "
                      "pass --job-id explicitly to choose")
    return ids[0], None


def _emit(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False))


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="tune_cron")
    ap.add_argument("--job-id", default=None, help="cron job id (default: auto-discover by script/monitor/name)")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不修改 cron")
    args = ap.parse_args(argv)

    os.environ.setdefault("HERMES_HOME", str(Path.home() / ".hermes"))
    agent_src = os.environ.get("HERMES_AGENT_SRC") or str(Path.home() / ".hermes" / "hermes-agent")
    if agent_src not in sys.path:
        sys.path.insert(0, agent_src)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            import cron.jobs as cj
    except ImportError as e:
        venv_py = Path(agent_src) / "venv" / "bin" / "python3"
        if (not os.environ.get("HA_TUNE_REEXEC")) and venv_py.is_file() and Path(sys.executable).resolve() != venv_py.resolve():
            os.execve(str(venv_py), [str(venv_py), str(Path(__file__).resolve()), *sys.argv[1:]],
                      dict(os.environ, HA_TUNE_REEXEC="1"))
        _emit({"ok": False, "error": f"import cron.jobs failed: {type(e).__name__}: {e}"})
        return 1
    except Exception as e:
        _emit({"ok": False, "error": f"import cron.jobs failed: {type(e).__name__}: {e}"})
        return 1

    update_job = getattr(cj, "update_job", None)
    if not callable(update_job):
        _emit({"ok": False, "error": "cron.jobs.update_job unavailable"})
        return 1

    job_id, err = _resolve_job_id(cj, args.job_id)
    if err:
        _emit({"ok": False, "error": err})
        return 2

    if args.dry_run:
        _emit({"ok": True, "dry_run": True, "job_id": job_id, "enabled_toolsets": TOOLSETS})
        return 0

    get_job = getattr(cj, "get_job", None)
    if callable(get_job):
        try:
            with contextlib.redirect_stdout(buf):
                existing = get_job(job_id)
        except Exception:
            existing = None
        if not existing:
            _emit({"ok": False, "job_id": job_id, "error": "job not found"})
            return 2

    try:
        with contextlib.redirect_stdout(buf):
            updated = update_job(job_id, {"enabled_toolsets": TOOLSETS})
    except KeyError as e:
        _emit({"ok": False, "job_id": job_id, "error": f"job not found: {e}"})
        return 2
    except Exception as e:
        _emit({"ok": False, "job_id": job_id, "error": f"{type(e).__name__}: {e}"})
        return 1

    job = updated if isinstance(updated, dict) else None
    if job is None and callable(get_job):
        try:
            with contextlib.redirect_stdout(buf):
                job = get_job(job_id)
        except Exception:
            job = None
    _emit({"ok": True, "job_id": job_id,
           "enabled_toolsets": (job or {}).get("enabled_toolsets", TOOLSETS) if isinstance(job or {}, dict) else TOOLSETS})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
