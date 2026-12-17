"""Tests for shadow mode: the switch, the outbox and doctor's take on it.

Shadow mode is "run everything a real run runs, deliver nothing": what a real run
would have sent goes to outbox/ instead of to Hermes, so the owner can read what
the install would have said in the middle of a real week without one ping
landing. Nothing here touches the delivery seam itself (that is the next step) —
only the settings/env switch, the outbox files and doctor.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from test_followups import (FOLLOWUPS, Home, OWNER, load_plugin,
                            tz_at_hour)  # noqa: E402


def _load_followups():
    """followups.py as a module: shadow_on / outbox_path / record_shadow are plain
    functions, and driving them through a subprocess would hide exactly what is
    under test (the env override, the path math, the permissions)."""
    spec = importlib.util.spec_from_file_location("fu_shadow_probe", FOLLOWUPS)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


FU = _load_followups()


def _is_posix() -> bool:
    """chmod is honoured on POSIX; on Windows it only touches the read-only bit."""
    return os.name != "nt"


def _local_date() -> str:
    """Today's date in the zone the plugin uses (AUTONOMY_TZ, then the system)."""
    return datetime.fromtimestamp(time.time(), FU.local_tz()).strftime("%Y-%m-%d")


class Outbox(Home):
    """The switch and the outbox files it will write to."""

    def setUp(self):
        super().setUp()
        self.setup_owner()

    def settings(self) -> dict:
        p = self.home / "plugin-data" / "hermes-autonomous" / "settings.json"
        return json.loads(p.read_text(encoding="utf-8"))

    def shadow(self) -> bool:
        return json.loads(self.fu("shadow").stdout)["on"]

    def test_default_is_off(self):
        self.assertFalse(self.shadow())
        # A setup that does not mention shadow stores the explicit default, false;
        # an owner's later --no-shadow survives it either way (setdefault).
        self.assertFalse(self.settings().get("shadow", False))

    def test_setup_flag_round_trips(self):
        self.fu("setup", "--owner-id", OWNER, "--dm-target", f"telegram:{OWNER}", "--shadow")
        self.assertTrue(self.shadow())
        self.assertTrue(self.settings()["shadow"])
        self.fu("setup", "--owner-id", OWNER, "--dm-target", f"telegram:{OWNER}", "--no-shadow")
        self.assertFalse(self.shadow())
        self.assertFalse(self.settings()["shadow"])

    def test_setup_without_the_flag_keeps_the_choice(self):
        # shadow is the owner's call: a setup that does not mention it must not
        # silently switch the delivery back on (or off).
        self.fu("setup", "--owner-id", OWNER, "--dm-target", f"telegram:{OWNER}", "--shadow")
        self.fu("setup", "--owner-id", OWNER, "--dm-target", f"telegram:{OWNER}")
        self.assertTrue(self.shadow())
        self.assertTrue(self.settings()["shadow"])
        self.fu("setup", "--owner-id", OWNER, "--dm-target", f"telegram:{OWNER}", "--no-shadow")
        self.fu("setup", "--owner-id", OWNER, "--dm-target", f"telegram:{OWNER}")
        self.assertFalse(self.shadow())
        self.assertFalse(self.settings()["shadow"])

    def test_env_wins_over_settings(self):
        # The env override is asserted in-process (a CLI subprocess would get its
        # env from Home.env, which strips AUTONOMY_* on purpose).
        self.fu("setup", "--owner-id", OWNER, "--dm-target", f"telegram:{OWNER}", "--shadow")
        self.assertTrue(self.shadow())
        self.assertTrue(self.settings()["shadow"])
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home),
                                         "AUTONOMY_SHADOW": "0"}):
            self.assertFalse(FU.shadow_on())
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home),
                                         "AUTONOMY_SHADOW": "1"}):
            self.assertTrue(FU.shadow_on())
        # No override: settings.json decides again.
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)}):
            self.assertTrue(FU.shadow_on())

    def test_env_reaches_the_cli(self):
        # The CLI reads the same switch, so an operator can flip an install on or
        # off without touching settings.json.
        env = {**self.env, "AUTONOMY_SHADOW": "1"}
        p = subprocess.run([sys.executable, str(FOLLOWUPS), "shadow"],
                           capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(json.loads(p.stdout), {"on": True})
        env["AUTONOMY_SHADOW"] = "0"
        p = subprocess.run([sys.executable, str(FOLLOWUPS), "shadow"],
                           capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(json.loads(p.stdout), {"on": False})

    def test_env_turns_it_on_without_a_settings_key(self):
        # A test container flips an install on without editing its settings.
        self.assertFalse(self.settings().get("shadow", False))
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home),
                                         "AUTONOMY_SHADOW": "1"}):
            self.assertTrue(FU.shadow_on())
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)}):
            self.assertFalse(FU.shadow_on())

    def test_outbox_dir_is_private_and_next_to_the_db(self):
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)}):
            d = FU.outbox_dir()
            self.assertEqual(d.parent, self.home / "plugin-data" / "hermes-autonomous")
            self.assertTrue(d.is_dir())
            if _is_posix():
                self.assertEqual(os.stat(d).st_mode & 0o777, 0o700)

    def test_outbox_path_is_todays_local_date(self):
        # The name is the local date: the owner reads one day at a time.
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)}):
            p = FU.outbox_path()
            self.assertEqual(p.parent, FU.outbox_dir())
            self.assertEqual(p.name, f"{_local_date()}.jsonl")
            self.assertFalse(p.exists(), "the path alone must not create the file")

    def test_record_shadow_writes_one_line(self):
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)}):
            p = FU.record_shadow([1, 2], "hi there\nline two", f"telegram:{OWNER}")
            self.assertEqual(p, FU.outbox_path())
            lines = p.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            doc = json.loads(lines[0])
            self.assertEqual(doc["ids"], [1, 2])
            self.assertEqual(doc["text"], "hi there\nline two")
            self.assertEqual(doc["target"], f"telegram:{OWNER}")
            self.assertEqual(doc["reason"], "shadow")
            # "at" parses, and it is now (not a future time).
            at = datetime.fromisoformat(doc["at"])
            self.assertAlmostEqual(at.timestamp(), time.time(), delta=60)

    def test_record_shadow_appends(self):
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)}):
            p1 = FU.record_shadow([1], "first", f"telegram:{OWNER}")
            p2 = FU.record_shadow([3], "second", f"telegram:{OWNER}")
            self.assertEqual(p1, p2)
            lines = p1.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual([json.loads(l)["ids"] for l in lines], [[1], [3]])

    def test_record_shadow_permissions(self):
        if not _is_posix():
            raise unittest.SkipTest("chmod only means something on POSIX")
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)}):
            p = FU.record_shadow([1], "hi", f"telegram:{OWNER}")
            self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(p.parent).st_mode & 0o777, 0o700)

    def test_record_shadow_creates_only_the_outbox_file(self):
        # The outbox is the only new file: no hermes, no send receipt.
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)}):
            before = {x.name for x in self.home.rglob("*") if x.is_file()}
            FU.record_shadow([1], "hi", f"telegram:{OWNER}")
            added = {x.name for x in self.home.rglob("*") if x.is_file()} - before
            self.assertEqual(added, {f"{_local_date()}.jsonl"})


class OutboxDate(Home):
    """outbox_path() follows the local clock, and the TZ the owner configured."""

    def setUp(self):
        super().setUp()
        self.setup_owner()

    def test_path_follows_the_configured_timezone(self):
        tz = tz_at_hour(0)  # the local hour is 0 in this zone
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home),
                                         "AUTONOMY_TZ": tz}):
            self.assertEqual(FU.outbox_path().stem,
                             datetime.fromtimestamp(time.time(), FU.local_tz()).strftime(
                                 "%Y-%m-%d"))

    def test_record_shadow_with_explicit_now(self):
        # now= makes the file name deterministic: no wall-clock dependence, and a
        # fake clock plugs into the same argument.
        ts = time.time()
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)}):
            p = FU.record_shadow([1], "hi", f"telegram:{OWNER}", now=ts)
            self.assertEqual(p.stem,
                             datetime.fromtimestamp(ts, FU.local_tz()).strftime("%Y-%m-%d"))
            line = json.loads(p.read_text(encoding="utf-8").splitlines()[-1])
            # "at" is written at second precision, so the compare rounds to the second.
            self.assertAlmostEqual(datetime.fromisoformat(line["at"]).timestamp(), ts, delta=1)


class ShadowDoctor(Home):
    """doctor: shadow on is a state to name loudly, not a fault to fail on."""

    def setUp(self):
        super().setUp()
        self.setup_owner()
        # A healthy install: a job the plugin owns, so "ok" can only turn on
        # something these checks say.
        scripts = self.home / "scripts"
        scripts.mkdir(exist_ok=True)
        for name in ("followup-wake.py", "followup-digest.py"):
            (scripts / name).write_text("")
        store = self.home / "cron"
        store.mkdir(parents=True, exist_ok=True)
        (store / "jobs.json").write_text(json.dumps({"jobs": [self.job()]}))

    def job(self, **over) -> dict:
        j = {"id": "a1b2c3", "name": "proactive follow-ups",
             "prompt": "Read /x/prompts/review.md and follow it", "skills": [],
             "model": None, "script": "followup-digest.py",
             "monitor_script": "followup-wake.py", "deliver": "local"}
        j.update(over)
        return j

    def report(self, *args: str) -> dict:
        p = self.run_cli(FOLLOWUPS, "doctor", "--json", *args)
        return json.loads(p.stdout)

    def shadow_check(self, rep: dict) -> dict:
        return next(c for c in rep["checks"] if c["name"] == "settings.shadow")

    def shadow(self) -> bool:
        return json.loads(self.fu("shadow").stdout)["on"]

    def set_shadow(self, on: bool):
        self.fu("setup", "--owner-id", OWNER, "--dm-target", f"telegram:{OWNER}",
                "--shadow" if on else "--no-shadow")

    def test_off_is_ok_and_the_check_is_present(self):
        rep = self.report()
        c = self.shadow_check(rep)
        self.assertEqual((c["status"], c["detail"]), ("OK", "false"))
        self.assertTrue(rep["ok"], rep)

    def test_on_is_a_warn_that_does_not_fail_the_run(self):
        self.set_shadow(True)
        rep = self.report()
        c = self.shadow_check(rep)
        self.assertEqual(c["status"], "WARN")
        self.assertIn("shadow mode: nothing is delivered", c["detail"])
        self.assertIn("outbox/", c["detail"])
        self.assertTrue(rep["ok"], "shadow must not fail a healthy install")

    def test_fix_does_not_turn_shadow_off(self):
        self.set_shadow(True)
        rep = self.report("--fix")
        c = self.shadow_check(rep)
        self.assertEqual(c["status"], "WARN")
        self.assertFalse(c["fixed"])
        self.assertTrue(self.shadow(), "--fix must leave the switch alone")
        # It names the command that would end it, and nothing to fix by itself.
        self.assertTrue(any("setup --no-shadow" in s
                            for s in rep["suggested_commands"]), rep["suggested_commands"])
        self.assertTrue(any("followups.py" in s
                            for s in rep["suggested_commands"]))

    def test_off_names_no_command(self):
        rep = self.report("--fix")
        self.assertFalse(any("setup --no-shadow" in s
                             for s in rep["suggested_commands"]))

    def test_text_output_shows_the_warning(self):
        self.set_shadow(True)
        p = self.run_cli(FOLLOWUPS, "doctor")
        self.assertIn("[WARN ] settings.shadow", p.stdout)
        self.assertIn("outbox/", p.stdout)

    def test_check_shape_is_unchanged(self):
        # The JSON contract of a check entry is part of the plugin's interface.
        rep = self.report()
        for c in rep["checks"]:
            self.assertEqual(set(c), {"name", "status", "detail", "fixed"})

    def test_no_job_still_fails_with_shadow_on(self):
        # Shadow must not hide a real fault: no cron job, so the run fails even
        # though the shadow WARN is present and non-blocking.
        self.set_shadow(True)
        (self.home / "cron" / "jobs.json").unlink()
        p = self.run_cli(FOLLOWUPS, "doctor", "--json")
        rep = json.loads(p.stdout)
        self.assertFalse(rep["ok"])
        self.assertEqual(self.shadow_check(rep)["status"], "WARN")
        self.assertEqual([c["status"] for c in rep["checks"]
                         if c["name"] == "cron"], ["WARN"])


class ShadowReadonly(Home):
    """`shadow` is a read-only probe: it must not create anything."""

    def setUp(self):
        super().setUp()
        self.setup_owner()

    def test_shadow_creates_no_files(self):
        files = {x.name for x in self.home.rglob("*") if x.is_file()}
        self.assertEqual(json.loads(self.fu("shadow").stdout), {"on": False})
        after = {x.name for x in self.home.rglob("*") if x.is_file()}
        self.assertEqual(files, after)

    def test_unconfigured_home_answers_the_env_switch(self):
        # No settings at all: the probe still answers (it is a switch, not a lookup
        # that needs an owner).
        p = subprocess.run([sys.executable, str(FOLLOWUPS), "shadow"],
                           capture_output=True, text=True,
                           env={**self.env, "AUTONOMY_SHADOW": "1"}, timeout=30)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(json.loads(p.stdout), {"on": True})

    def test_chat_command_does_not_expose_the_switch(self):
        # The switch is flipped from the CLI (setup), never from a chat command:
        # "shadow" is not in the allowed list, so /followups shadow is a listing.
        os.environ["HERMES_HOME"] = str(self.home)
        plugin = load_plugin()
        self.assertNotIn("shadow", plugin._WRITES)
        out = plugin._followups_command("shadow")
        self.assertNotEqual(out, '{"on": false}')
        self.assertNotIn('"on"', out)


if __name__ == "__main__":
    unittest.main()