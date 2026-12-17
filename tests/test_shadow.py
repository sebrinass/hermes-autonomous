"""Tests for shadow mode: the switch, the outbox and doctor's take on it.

Shadow mode is "run everything a real run runs, deliver nothing": what a real run
would have sent goes to outbox/ instead of to Hermes, so the owner can read what
the install would have said in the middle of a real week without one ping
landing. The switch, the outbox files and doctor are one half of it; the other
half is the delivery seam: with shadow on, `send` runs every gate and refuses
exactly like a real send, then hands nothing to Hermes.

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
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from test_followups import (FOLLOWUPS, Home, OWNER, ROOT, load_plugin,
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


class ShadowSend(Home):
    """The delivery seam: shadow mode keeps every gate and delivers nothing.

    The point of the exercise is that a shadowed send is indistinguishable from a
    real one until it is delivered: same ids checks, same text limits, same
    cooldown — and then no Hermes call, no receipt, no booked followup.
    """

    BODY = "☔ Tokyo tomorrow: rain\nTake an umbrella\n"

    def setUp(self):
        super().setUp()
        self.setup_shadow()
        self.a = self.add("trip", why="utility")
        self.b = self.add("throat", why="care")

    def setup_shadow(self, on: bool = True):
        self.fu("setup", "--owner-id", OWNER, "--dm-target", f"telegram:{OWNER}",
                "--timezone", self.tz, "--shadow" if on else "--no-shadow")

    # -- helpers ---------------------------------------------------------------

    def send(self, ids, body: str | None = None, rc: int = 0) -> dict:
        p = self.run_cli(FOLLOWUPS, "send", "--ids", ",".join(str(i) for i in ids),
                         stdin=self.BODY if body is None else body)
        self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def send_calls(self) -> list[list[str]]:
        """Hermes calls that would have delivered a message."""
        return [c for c in self.hermes_calls() if c[:1] == ["send"]]

    def sends_jsonl(self) -> list[dict]:
        f = self.bin / "sends.jsonl"
        return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []

    def outbox_file(self) -> Path:
        """Today's outbox file in the zone the install was set up with."""
        from zoneinfo import ZoneInfo
        name = datetime.fromtimestamp(time.time(), ZoneInfo(self.tz)).strftime("%Y-%m-%d")
        return self.home / "plugin-data" / "hermes-autonomous" / "outbox" / f"{name}.jsonl"

    def outbox_lines(self) -> list[dict]:
        p = self.outbox_file()
        return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []

    def kv(self) -> dict:
        return {r["k"]: float(r["v"]) for r in self.db().execute("SELECT * FROM kv")}

    def set_last_send(self, ago_s: float):
        c = self.db()
        c.execute("INSERT INTO kv(k,v) VALUES('last_send',?) ON CONFLICT(k) DO UPDATE SET "
                  "v=excluded.v", (str(time.time() - ago_s),))
        c.commit()

    # -- the shadowed path -----------------------------------------------------

    def test_send_is_shadowed_and_delivers_nothing(self):
        out = self.send([self.b, self.a])
        self.assertEqual(out["ok"], True)
        self.assertTrue(out["shadow"], out)
        self.assertFalse(out["recorded"], out)
        self.assertEqual(out["would_send"], {"ids": [self.b, self.a],
                                                "text": self.BODY.strip(),
                                                "target": f"telegram:{OWNER}"}, out)
        self.assertEqual(Path(out["outbox"]), self.outbox_file(), out)
        self.assertEqual(self.send_calls(), [], "hermes send must not be called")
        self.assertFalse((self.bin / "sends.jsonl").exists())
        self.assertEqual(len(self.outbox_lines()), 1)

    def test_the_line_carries_what_would_have_gone_out(self):
        self.send([self.b, self.a])
        [line] = self.outbox_lines()
        self.assertEqual(set(line), {"at", "ids", "text", "target", "reason"})
        self.assertEqual(line["ids"], [self.b, self.a], "ids go out in the order chosen")
        self.assertEqual(line["text"], self.BODY.strip())
        self.assertEqual(line["target"], f"telegram:{OWNER}")
        self.assertEqual(line["reason"], "shadow")
        self.assertAlmostEqual(datetime.fromisoformat(line["at"]).timestamp(), time.time(), delta=60)

    def test_the_followup_is_not_booked_but_the_cooldown_runs(self):
        before = self.snapshot()
        t0 = time.time()
        self.send([self.a])
        after = self.snapshot()
        for table in ("followups", "watermark", "log"):
            self.assertEqual(after[table], before[table], table)
        r = self.row(self.a)
        self.assertEqual((r["sends"], r["checks"], r["sent_at"], r["sent_msg_id"],
                         r["sent_text"], r["outcome"]), (0, 0, None, None, "", None))
        self.assertGreaterEqual(self.kv()["last_send"], t0, "the 90 minute clock starts")

    def test_refusals_are_unchanged_and_fill_no_outbox(self):
        more = [self.add(f"x{i}", why="utility") for i in range(2)]
        cases = (([999], None, "not_found"),
                 ([self.a, self.b, *more], None, "too_many_ids"),
                 ([self.a], "\n".join(f"line {i}" for i in range(7)), "too_many_lines"))
        for ids, body, reason in cases:
            with self.subTest(reason=reason):
                out = self.send(ids, body, rc=2)
                self.assertEqual((out["ok"], out["refused"]), (False, reason), out)
        self.assertEqual(self.send_calls(), [])
        self.assertFalse(self.outbox_file().exists(), "a refusal is not a shadowed send")

    def test_silence_wins_over_shadow(self):
        # Silenced means nothing at all, not even a would-be line in the outbox.
        self.fu("silence", "--reason", "a quiet week")
        out = self.send([self.a], rc=2)
        self.assertEqual((out["ok"], out["refused"]), (False, "silenced"), out)
        self.assertEqual(self.send_calls(), [])
        self.assertFalse(self.outbox_file().exists())

    def test_cooling_wins_over_shadow(self):
        self.set_last_send(30 * 60)
        out = self.send([self.a], rc=2)
        self.assertEqual(out["refused"], "cooling")
        self.assertFalse(self.outbox_file().exists())

    def test_two_shadow_sends_two_lines_two_clocks(self):
        t0 = time.time()
        self.send([self.a])
        first = self.kv()["last_send"]
        self.assertGreaterEqual(first, t0)
        self.set_last_send(3 * 3600)  # the cooldown is a fact about the last message
        t1 = time.time()
        self.send([self.b])
        second = self.kv()["last_send"]
        self.assertEqual(len(self.outbox_lines()), 2)
        self.assertEqual([l["ids"] for l in self.outbox_lines()], [[self.a], [self.b]])
        self.assertGreater(second, first)
        self.assertGreaterEqual(second, t1)
        for fid in (self.a, self.b):
            self.assertEqual(self.row(fid)["sends"], 0)

    def test_the_same_ids_can_still_go_out_for_real(self):
        # A shadow line is not a receipt: turning the switch off must leave the
        # same ids free to be sent, one real message later.
        self.send([self.a])
        self.assertEqual(self.row(self.a)["sends"], 0)
        self.set_last_send(3 * 3600)
        self.setup_shadow(False)
        out = self.send([self.a])
        self.assertEqual(out["ok"], True)
        self.assertNotIn("shadow", out)
        self.assertEqual(self.row(self.a)["sends"], 1)
        self.assertEqual(len(self.outbox_lines()), 1)

    def test_a_real_send_looks_nothing_like_a_shadow_one(self):
        # Regression: with the switch off the old contract stands, untouched.
        self.setup_shadow(False)
        out = self.send([self.a])
        self.assertEqual(out, {"ok": True, "msg_id": "m-1", "ids": [self.a], "sent": 1})
        self.assertNotIn("shadow", out)
        self.assertEqual(len(self.sends_jsonl()), 1)
        self.assertEqual(self.sends_jsonl()[0]["body"], self.BODY.strip())
        self.assertFalse((self.home / "plugin-data" / "hermes-autonomous" / "outbox").exists(),
                         "nothing was shadowed, so there is nothing to keep")


class ShadowSendViaEnv(ShadowSend):
    """The env switch alone turns the delivery off, without a settings key."""

    def setup_shadow(self, on: bool = True):
        self.fu("setup", "--owner-id", OWNER, "--dm-target", f"telegram:{OWNER}",
                "--timezone", self.tz)
        self.env["AUTONOMY_SHADOW"] = "1" if on else "0"

    def test_the_env_switch_alone_delivers_nothing(self):
        settings = json.loads(
            (self.home / "plugin-data" / "hermes-autonomous" / "settings.json").read_text(
                encoding="utf-8"))
        # setup stores the explicit default, false: nothing asked for the switch.
        self.assertFalse(settings.get("shadow"), "no settings key was written")
        out = self.send([self.a])
        self.assertTrue(out["shadow"], out)
        self.assertEqual(len(self.outbox_lines()), 1)
        self.assertEqual(self.send_calls(), [])


class ShadowTimeline(Home):
    """`log --timeline`: the outbox and the board's decisions, one pass.

    A shadowed send is recorded nowhere but the outbox, and a decision nowhere
    but the log table, so the owner would otherwise have to read both by hand.
    The timeline merges them newest-first, newest line on top.
    """

    def setUp(self):
        super().setUp()
        self.setup_shadow()
        self.a = self.add("trip", why="utility")
        self.b = self.add("throat", why="care")

    def setup_shadow(self, on: bool = True):
        self.fu("setup", "--owner-id", OWNER, "--dm-target", f"telegram:{OWNER}",
                 "--timezone", self.tz, "--shadow" if on else "--no-shadow")

    # -- helpers ---------------------------------------------------------------

    def outbox(self) -> Path:
        return self.home / "plugin-data" / "hermes-autonomous" / "outbox"

    def outbox_line(self, name: str, at: float, ids, text: str) -> Path:
        """One would-be DM written straight into the outbox, the way `send` does."""
        d = self.outbox()
        d.mkdir(parents=True, exist_ok=True)
        p = d / name
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": datetime.fromtimestamp(at, timezone.utc)
                                 .isoformat(timespec="seconds"),
                                 "ids": list(ids), "text": text,
                                 "target": f"telegram:{OWNER}", "reason": "shadow"}) + "\n")
        return p

    def send(self, ids) -> dict:
        p = self.run_cli(FOLLOWUPS, "send", "--ids", ",".join(str(i) for i in ids),
                          stdin="☔ Tokyo tomorrow: rain\nTake an umbrella\n")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def decide(self, fid: int, reason: str = "no news on checkup results") -> dict:
        return self.apply({"decisions": [{"id": fid, "action": "silent", "reason": reason}],
                          "watermark": 1.0})

    def decide_line(self, at: float, fid: int, reason: str = "old news") -> None:
        """A decision with its own clock: the timeline test needs a controlled order,
        and an `apply` that runs after a send would always read as the newer one."""
        c = self.db()
        c.execute("INSERT INTO log(run_at,kind,payload) VALUES(?,?,?)",
                  (at, "apply", json.dumps(
                      {"decisions": [{"id": fid, "action": "silent", "reason": reason}],
                       "watermark": 1.0}, ensure_ascii=False)))
        c.commit()

    def timeline(self, days: int | None = None) -> str:
        args = ["log", "--timeline"] + (["--days", str(days)] if days is not None else [])
        return self.fu(*args).stdout

    def send_day(self) -> str:
        """The outbox file name a shadow send writes to today (the install's zone)."""
        from zoneinfo import ZoneInfo
        return datetime.fromtimestamp(time.time(), ZoneInfo(self.tz)).strftime("%Y-%m-%d")

    def yesterday_file(self, at: float) -> str:
        from zoneinfo import ZoneInfo
        return datetime.fromtimestamp(at, ZoneInfo(self.tz)).strftime("%Y-%m-%d") + ".jsonl"

    # -- the merged view -------------------------------------------------------

    def test_an_empty_board_and_outbox_are_not_an_error(self):
        out = self.timeline()
        self.assertEqual(out, "", out)
        # And a plain `log` on the same empty board still says so in its own words.
        self.assertIn("no reviews yet", self.fu("log").stdout)

    def test_shadow_and_decision_share_one_timeline(self):
        # A decision back-dated a minute, so the shadow send is the newer of the two.
        self.decide_line(time.time() - 60, self.b, "no news on checkup results")
        self.send([self.b, self.a])
        out = self.timeline()
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        # The newer one comes first: the send, not the decision.
        self.assertIn("[shadow]", lines[0])
        self.assertIn(f"ids {self.b},{self.a}", lines[0])
        self.assertIn("☔ Tokyo tomorrow: rain", lines[0])
        self.assertIn("[decided]", lines[1])
        self.assertIn(f"#{self.b} silent", lines[1])
        self.assertIn("no news on checkup results", lines[1])
        for line in lines:
            self.assertRegex(line, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2} \[(?:shadow|decided)\] ", line)

    def test_days_zero_shows_nothing(self):
        self.decide_line(time.time() - 60, self.b)
        self.send([self.a])
        self.assertEqual(self.timeline(0), "", self.timeline(0))

    def test_days_filters_by_each_sources_own_clock(self):
        today = self.send_day() + ".jsonl"
        old = time.time() - 36 * 3600
        self.outbox_line(self.yesterday_file(old), old, [self.b], "yesterday's would-be DM")
        self.decide_line(old, self.b, "old news")
        self.send([self.a])
        recent = self.timeline(1)
        self.assertIn("[shadow]", recent)
        self.assertNotIn("yesterday's would-be DM", recent, recent)
        self.assertNotIn("old news", recent, recent)
        wider = self.timeline(2)
        self.assertIn("yesterday's would-be DM", wider)
        self.assertIn("old news", wider)
        self.assertTrue((self.outbox() / today).exists())

    def test_a_multiline_message_reads_as_one_line(self):
        p = self.run_cli(FOLLOWUPS, "send", "--ids", str(self.a),
                          stdin="line one\nline two\nline three\n")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        out = self.timeline()
        lines = out.splitlines()
        self.assertEqual(len(lines), 1, out)
        self.assertIn("line one", lines[0])
        self.assertNotIn("line two", out)
        self.assertNotIn("line three", out)
        self.assertRegex(lines[0], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2} \[shadow\] ")

    def test_a_plain_log_is_unchanged(self):
        # Regression for the ordinary reading: reviews and silence records, no timeline.
        self.decide(self.b)
        self.fu("silence", "--reason", "busy week")
        out = self.fu("log").stdout
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertIn("silence set", lines[0])
        self.assertIn("model", lines[0])
        self.assertIn("mode=review", lines[1])
        self.assertNotIn("[", out, "a plain log never shows the timeline tags")
        self.assertNotIn("[shadow]", out)

    def test_the_timeline_never_lies_about_a_real_send(self):
        # The outbox holds only shadowed messages: with the switch off, nothing lands.
        self.setup_shadow(False)
        out = self.send([self.a])
        self.assertFalse(out.get("shadow"), out)
        self.assertEqual(self.timeline(), "", self.timeline())


class ShadowTimelineCommand(Home):
    """/followups log --timeline: the chat wrapper forwards the flags it is given."""

    def setUp(self):
        super().setUp()
        self.setup_owner()
        os.environ["HERMES_HOME"] = str(self.home)  # restored by Home's environ patch
        self.plugin = load_plugin()
        self.calls: list[list] = []

    def argv(self, raw: str) -> list:
        """The command line a chat call would build, without running it."""
        def fake_run(cmd, **kw):
            self.calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "ok", "")
        with mock.patch.object(self.plugin.subprocess, "run", fake_run):
            self.plugin._followups_command(raw)
        return self.calls[-1]

    def test_log_timeline_is_forwarded(self):
        cmd = self.argv("log --timeline")
        self.assertIn("log", cmd)
        self.assertIn("--timeline", cmd)
        self.assertNotIn("--days", cmd, "the window stays at its default")

    def test_log_days_is_forwarded(self):
        cmd = self.argv("log --timeline --days 30")
        i = cmd.index("--days")
        self.assertEqual(cmd[i + 1], "30")
        self.assertLess(cmd.index("--timeline"), i)

    def test_a_plain_log_still_works(self):
        cmd = self.argv("log")
        self.assertEqual(cmd[-1], "log")
        self.assertNotIn("--timeline", cmd)

    def test_log_is_not_a_write(self):
        self.assertNotIn("log", self.plugin._WRITES)


class ShadowReadme(unittest.TestCase):
    """The READMEs say how to switch shadow on and where the outbox lives."""

    def test_both_readmes_cover_shadow(self):
        for name in ("README.md", "README.zh-CN.md"):
            text = (ROOT / name).read_text(encoding="utf-8")
            for needle in ("shadow", "outbox", "setup --shadow", "log --timeline",
                          "AUTONOMY_SHADOW"):
                self.assertIn(needle, text, f"{name}: {needle}")

    def test_both_readmes_disclose_agent_shell_and_decider(self):
        # The disclosure contract of the plugin: what it reads, runs and calls.
        for name in ("README.md", "README.zh-CN.md"):
            text = (ROOT / name).read_text(encoding="utf-8")
            for needle in ("hermes send", "hermes -z", "followups.py apply", "scripts/decide.py"):
                self.assertIn(needle, text, f"{name}: {needle}")

    def test_review_prompt_names_the_shadow_reply(self):
        text = (ROOT / "prompts" / "review.md").read_text(encoding="utf-8")
        s4 = text.split("## 4.", 1)[1].split("## 5.", 1)[0]
        self.assertIn('"shadow": true', s4)
        self.assertIn("**sent**", s4)
        self.assertIn("never retry it", s4)


if __name__ == "__main__":
    unittest.main()