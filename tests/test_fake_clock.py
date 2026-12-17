"""The injectable clock: --now / AUTONOMY_FAKE_NOW across followups, wake, diary.

The point of a fake clock is that a week of board state can be walked in seconds
by the replay runner. These tests pin the contract: every "what time is it" in the
three scripts asks the same place, an explicit spec beats the environment, the
environment beats the wall clock, a bad spec is an error (never a silent fall back
to real time), and with no spec at all nothing changes.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import diary  # noqa: E402
import followups  # noqa: E402
from test_followups import FOLLOWUPS, Home, WAKE, tz_at_hour  # noqa: E402

DIARY = Path(__file__).resolve().parent.parent / "scripts" / "diary.py"


def zone_at(hour: int):
    """(ZoneInfo, name) for a fixed offset whose local hour is ``hour`` right now:
    the same trick the night tests use, so none of this depends on the run time."""
    from zoneinfo import ZoneInfo
    name = tz_at_hour(hour)
    return ZoneInfo(name), name


class FakeClock(unittest.TestCase):
    """_now() / _parse_spec() in-process: precedence and error behaviour."""

    def setUp(self):
        super().setUp()
        self.override = followups._NOW_OVERRIDE
        self.cache = followups._CLOCK_CACHE
        import unittest.mock as m
        patch = m.patch.dict(os.environ, {}, clear=False)
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop("AUTONOMY_FAKE_NOW", None)

    def tearDown(self):
        followups._NOW_OVERRIDE = self.override
        followups._CLOCK_CACHE = self.cache
        super().tearDown()

    def test_real_clock_without_any_spec(self):
        # No env, no override: the real clock, and it stays the real clock while a
        # replay is not running.
        self.assertLess(abs(followups._now() - time.time()), 60)

    def test_env_offset_beats_wall_clock(self):
        real = time.time()
        os.environ["AUTONOMY_FAKE_NOW"] = "+2h"
        self.assertLess(abs(followups._now() - (real + 7200)), 60)

    def test_env_iso(self):
        tz, _ = zone_at(9)
        target = time.time() + 7200
        # Aware ISO: an offset in the string, so the parse cannot depend on the
        # machine's own zone.
        os.environ["AUTONOMY_FAKE_NOW"] = datetime.fromtimestamp(
            target, tz).isoformat(timespec="seconds")
        self.assertLess(abs(followups._now() - target), 1)

    def test_override_beats_env(self):
        os.environ["AUTONOMY_FAKE_NOW"] = "+3h"
        followups._NOW_OVERRIDE = 1234567890.0
        self.assertEqual(followups._now(), 1234567890.0)

    def test_relative_spec_is_measured_from_the_fake_clock(self):
        real = time.time()
        os.environ["AUTONOMY_FAKE_NOW"] = "+2h"
        # +2h on top of a clock already two hours ahead of the real one.
        self.assertLess(abs(followups._parse("+2h") - (real + 4 * 3600)), 60)
        # ...and a negative offset walks back through that same fake clock.
        self.assertLess(abs(followups._parse("-90m") - (real + 7200 - 5400)), 60)

    def test_bad_env_spec_raises_instead_of_falling_back(self):
        os.environ["AUTONOMY_FAKE_NOW"] = "tomorrow"
        # Every read of the clock fails: nothing may quietly switch back to the
        # real one and start replaying the wrong week.
        with self.assertRaises(SystemExit):
            followups._now()
        with self.assertRaises(SystemExit):
            followups._now()

    def test_spec_is_cached_for_the_whole_process(self):
        followups._NOW_OVERRIDE = time.time()
        self.assertEqual(followups._now(), followups._now())

    def test_bad_spec_names_what_it_could_not_read(self):
        try:
            followups._parse_spec("tomorrow")
        except SystemExit as e:
            self.assertIn("tomorrow", str(e))
        else:
            self.fail("_parse_spec accepted a spec it cannot read")


@contextmanager
def with_env(self, **extra):
    """Run a CLI with a temporary override of the subprocess environment."""
    old = self.env
    env = dict(old)
    env.pop("AUTONOMY_FAKE_NOW", None)
    env.update(extra)
    self.env = env
    try:
        yield
    finally:
        self.env = old


class FakeClockCli(Home):
    """The entry points through a subprocess, the way cron reaches them."""

    def setUp(self):
        super().setUp()
        # A fixed offset: no DST, so a wall clock built here reads the same in the
        # subprocess whatever the run time.
        self.tz, self.tz_name = zone_at(9)
        self._added: list = []

    def run_now(self, script: Path, *args: str, now: str = "", **extra_env) -> str:
        with with_env(self, **extra_env):
            p = self.run_cli(script, *args)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def digest_now(self, spec: str, **extra_env) -> dict:
        return json.loads(self.run_now(FOLLOWUPS, "--now", spec, "digest", **extra_env))

    def wake_now(self, spec: str, **extra_env) -> str:
        return self.run_now(WAKE, "--now", spec, **extra_env).strip()

    def fake_at(self, hour: int) -> str:
        """An aware clock at a fixed local hour today, whatever the run time is.

        The offset is in the string on purpose: a naive one is read in the
        machine's own zone, which is not the zone under test. The night / morning
        tests need a wall clock they choose, not one that drifts with when the
        suite happens to run."""
        now = datetime.now(self.tz)
        return now.replace(hour=hour, minute=0, second=0, microsecond=0).isoformat(
            timespec="seconds")

    def set_last_send_at(self, when_iso: str) -> None:
        """kv holds epoch strings, which is what cmd_sent / cmd_send write."""
        epoch = str(datetime.fromisoformat(when_iso).timestamp())
        c = self.db()
        c.execute("INSERT INTO kv(k,v) VALUES('last_send',?) "
                  "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (epoch,))
        c.commit()

    def add_due(self, revisit: str, key: str = "due") -> int:
        """A followup whose revisit_at is an absolute aware time, so it is due
        wherever the clock happens to stand."""
        out = json.loads(self.fu("add", "--key", key, "--kind", "k", "--why", "care",
                                 "--subject", key, "--revisit-at", revisit).stdout)
        self._added.append(out["id"])
        return out["id"]

    def due_at(self, spec: str) -> str:
        """An aware revisit time one hour before ``spec``: set in the run before
        the one under test, so it is due once the clock reaches ``spec``."""
        base = datetime.fromisoformat(spec)
        return (base - timedelta(hours=1)).isoformat(timespec="seconds")


class SendGateOnFakeClock(FakeClockCli):
    """night / cooling / due, all read off the fake clock instead of the wall clock."""

    def setUp(self):
        super().setUp()
        self.fu("setup", "--owner-id", "4242", "--dm-target", "telegram:4242",
                "--timezone", self.tz_name)

    def test_night_on_the_fake_clock(self):
        at_night = self.fake_at(23)
        fid = self.add_due(revisit=self.due_at(at_night), key="night")
        d = self.digest_now(at_night)
        self.assertTrue(d["night"])
        self.assertFalse(d["may_send"])
        self.assertEqual(self.wake_now(at_night), "held night")

    def test_morning_on_the_fake_clock(self):
        at_morning = self.fake_at(9)
        fid = self.add_due(revisit=self.due_at(at_morning), key="morning")
        d = self.digest_now(at_morning)
        self.assertFalse(d["night"])
        self.assertTrue(d["may_send"])
        self.assertEqual(self.wake_now(at_morning), f"review ids {fid}")

    def test_cooldown_runs_from_the_fake_clock(self):
        at_morning = self.fake_at(9)
        fid = self.add_due(revisit=self.due_at(at_morning), key="cooling")
        ago = (datetime.fromisoformat(at_morning) - timedelta(minutes=30)).isoformat(
            timespec="seconds")
        self.set_last_send_at(ago)
        d = self.digest_now(at_morning)
        self.assertTrue(d["cooling"])
        self.assertEqual(self.wake_now(at_morning), "held cooling")
        # Two hours later the same send is outside the 90 minute window.
        later = (datetime.fromisoformat(at_morning) + timedelta(hours=2)).isoformat(
            timespec="seconds")
        self.assertEqual(self.wake_now(later), f"review ids {fid}")

    def test_digest_now_field_is_the_fake_time(self):
        before = time.time()
        got = datetime.fromisoformat(self.digest_now("+2h")["now"]).timestamp()
        self.assertGreater(got, before + 2 * 3600 - 60)
        self.assertLess(got, before + 2 * 3600 + 60)
        # The same spec through the environment says the same time.
        env_got = datetime.fromisoformat(
            self.digest_now("", AUTONOMY_FAKE_NOW="+2h")["now"]).timestamp()
        self.assertLess(abs(env_got - got), 60)
        # No spec at all: the real clock, to the minute.
        real = datetime.fromisoformat(self.digest_now("")["now"]).timestamp()
        self.assertLess(abs(real - before), 120)

    def test_bad_now_is_an_error_not_a_real_clock(self):
        with with_env(self):
            p = self.run_cli(FOLLOWUPS, "--now", "tomorrow", "digest")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("tomorrow", p.stdout + p.stderr)

    def test_now_flag_is_a_top_level_flag(self):
        # Argparse only sees it before the subcommand: it is not a subcommand flag.
        p = self.run_cli(FOLLOWUPS, "digest", "--now", "now")
        self.assertNotEqual(p.returncode, 0)


class DiaryOnFakeClock(unittest.TestCase):
    """diary is a separate engine: the same env, no followups import."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory(prefix="diary-fake-clock-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = dict(os.environ)
        self.env["BUBU_DIARY_HOME"] = str(self.root)
        self.env["BUBU_DIARY_TIMEZONE"] = "Asia/Shanghai"
        self.env.pop("AUTONOMY_FAKE_NOW", None)

    def run_cli(self, *args: str, **extra_env):
        import subprocess
        env = dict(self.env)
        env.update(extra_env)
        p = subprocess.run([sys.executable, str(DIARY), *args], capture_output=True,
                          text=True, encoding="utf-8", env=env, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_write_lands_in_the_fake_day(self):
        from zoneinfo import ZoneInfo
        today = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
        fake = "2026-06-01" if today != "2026-06-01" else "2026-06-02"
        self.run_cli("write", "--text", "one fake-clock entry",
                     AUTONOMY_FAKE_NOW=f"{fake}T09:30:00+08:00")
        self.assertTrue((self.root / "diary" / f"{fake}.md").exists())
        self.assertFalse((self.root / "diary" / f"{today}.md").exists(),
                         "the real day must stay untouched")

    def test_bad_spec_is_a_config_error(self):
        import subprocess
        p = subprocess.run([sys.executable, str(DIARY), "today"], capture_output=True,
                          text=True, env={**self.env, "AUTONOMY_FAKE_NOW": "tomorrow"})
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("AUTONOMY_FAKE_NOW", p.stderr)

    def test_resolve_now_reads_the_env(self):
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Shanghai")
        import unittest.mock as m
        with m.patch.dict(os.environ, {"AUTONOMY_FAKE_NOW": "2026-06-01T09:00:00+08:00"}):
            got = diary.resolve_now(None, tz)
        self.assertEqual((got.year, got.month, got.day, got.hour), (2026, 6, 1, 9))

    def test_resolve_now_without_env_is_the_real_clock(self):
        from zoneinfo import ZoneInfo
        os.environ.pop("AUTONOMY_FAKE_NOW", None)
        real = diary.resolve_now(None, ZoneInfo("Asia/Shanghai"))
        self.assertLess(abs(real.timestamp() - time.time()), 300)

    def test_diary_imports_nothing_from_followups(self):
        src = DIARY.read_text(encoding="utf-8")
        self.assertNotIn("followups", src)


if __name__ == "__main__":
    unittest.main()