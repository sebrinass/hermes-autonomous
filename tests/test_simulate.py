"""Tests for scripts/simulate.py: the day-long replay runner.

Nothing here calls a model. The replay is pure code walking a fake clock, so the
tests drive it three ways: the individual helpers (scenario loading, the fake
home, the deterministic policy), the assertion layer fed synthetic violations,
and one end-to-end run of scenarios/sim/busy-day.json through a subprocess.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import simulate  # noqa: E402

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
SIMULATE = SCRIPTS / "simulate.py"
BUSY_DAY = Path(__file__).resolve().parent.parent / "scenarios" / "sim" / "busy-day.json"

# Deliberately synthetic identities: the replay must never see a real one.
FOLLOWER = "uid:1000"
OWNER = "o9example00-abcdef@im.wechat"


def base_scenario(**over) -> dict:
    """A one-day scenario; tests copy it and then poke at one thing."""
    sc = {
        "name": "unit",
        "start": "2026-06-01T08:00:00+08:00",
        "tz": "Asia/Shanghai",
        "days": 1,
        "owner_ids": [FOLLOWER, OWNER],
        "dm_target": "local:test",
        "events": [
            {"at": "2026-06-01T09:10:00+08:00", "source": "weixin",
             "user_id": OWNER, "text": "今天嗓子有点疼"},
        ],
        "followups_rules": [
            {"match": "嗓子", "why": "care", "kind": "health",
             "subject": "嗓子疼", "revisit_in": "+2h"},
        ],
    }
    sc.update(over)
    return sc


def write_scenario(tmp: Path, doc: dict) -> Path:
    p = tmp / "scenario.json"
    p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return p


def state(**over) -> dict:
    """The minimal state assert_all() reads; replay fills in more of it."""
    st = {"scenario": base_scenario(), "home": "", "steps": [], "watermarks": [],
         "diary": {}}
    st.update(over)
    return st


class LoadScenarioTest(unittest.TestCase):
    def test_missing_field_is_named(self):
        sc = base_scenario()
        del sc["days"]
        with tempfile.TemporaryDirectory() as td:
            p = write_scenario(Path(td), sc)
            with self.assertRaises(simulate.ScenarioError) as ctx:
                simulate.load_scenario(p)
        self.assertIn("days", str(ctx.exception))

    def test_every_missing_field_is_named(self):
        with tempfile.TemporaryDirectory() as td:
            p = write_scenario(Path(td), {"name": "half", "start": "2026-06-01T08:00:00+08:00"})
            with self.assertRaises(simulate.ScenarioError) as ctx:
                simulate.load_scenario(p)
        for key in ("tz", "days", "owner_ids", "events", "followups_rules"):
            self.assertIn(key, str(ctx.exception))

    def test_unreadable_file_is_a_scenario_error(self):
        with self.assertRaises(simulate.ScenarioError):
            simulate.load_scenario(Path("/nonexistent/busy-day.json"))

    def test_loaded_scenario_round_trips(self):
        with tempfile.TemporaryDirectory() as td:
            p = write_scenario(Path(td), base_scenario())
            self.assertEqual(simulate.load_scenario(p)["days"], 1)


class MakeHomeTest(unittest.TestCase):
    def setUp(self):
        self.home = simulate.make_home(base_scenario())
        self.addCleanup(shutil.rmtree, self.home, True)

    def test_schema_is_the_test_helper_schema(self):
        """wake.py and followups.py read exactly these two tables; a replay that
        invented new ones would pass here and die in production."""
        c = sqlite3.connect(self.home / "state.db")
        cols = {r[1] for r in c.execute("PRAGMA table_info(sessions)")}
        msgs = {r[1] for r in c.execute("PRAGMA table_info(messages)")}
        c.close()
        self.assertEqual(cols, {"id", "source", "chat_type", "title", "user_id"})
        self.assertEqual(msgs, {"id", "session_id", "timestamp", "role", "content"})

    def test_events_land_in_the_right_sessions(self):
        c = sqlite3.connect(self.home / "state.db")
        c.row_factory = sqlite3.Row
        rows = c.execute(
            "SELECT m.timestamp, m.role, m.content, s.user_id, s.source, s.chat_type "
            "FROM messages m JOIN sessions s ON s.id=m.session_id").fetchall()
        c.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], "今天嗓子有点疼")
        self.assertEqual(rows[0]["user_id"], OWNER)
        self.assertEqual(rows[0]["source"], "weixin")
        self.assertEqual(rows[0]["chat_type"], "dm")
        self.assertEqual(rows[0]["role"], "user")

    def test_timestamp_is_the_scenario_time_not_now(self):
        c = sqlite3.connect(self.home / "state.db")
        ts = c.execute("SELECT timestamp FROM messages").fetchone()[0]
        c.close()
        want = datetime.fromisoformat("2026-06-01T09:10:00+08:00").timestamp()
        self.assertAlmostEqual(ts, want, delta=1.0)

    def test_fake_hermes_is_on_the_front_of_path(self):
        bin_ = simulate.make_fake_hermes(self.home)
        self.assertTrue((bin_ / "hermes").exists())
        env = simulate._subprocess_env(self.home, 1000.0, simulate._zone("Asia/Shanghai"))
        self.assertEqual(env["PATH"].split(os.pathsep)[0], str(bin_))
        self.assertEqual(env["HERMES_HOME"], str(self.home))
        self.assertTrue(env["AUTONOMY_FAKE_NOW"])
        self.assertEqual(env["AUTONOMY_TZ"], "Asia/Shanghai")


class PolicyTest(unittest.TestCase):
    """decide_policy is the stand-in for the review agent: fixed ladder, no model."""

    def _scn(self) -> dict:
        return base_scenario()

    def test_capture_hit_books_a_followup(self):
        dig = {"mode": "capture",
               "messages": [{"t": "x", "role": "user", "src": "weixin/dm",
                            "text": "今天嗓子有点疼"}],
               "followups": [], "next_watermark": 1.0}
        doc = simulate.decide_policy(dig, self._scn(), 3)
        self.assertEqual(len(doc["new_followups"]), 1)
        f = doc["new_followups"][0]
        self.assertEqual(f["why"], "care")
        self.assertEqual(f["subject"], "嗓子疼")
        self.assertEqual(f["revisit_at"], "+2h")
        self.assertTrue(f["key"].startswith("health-"))
        self.assertEqual(doc["sends"], [])

    def test_capture_miss_books_nothing(self):
        dig = {"mode": "capture",
               "messages": [{"t": "x", "role": "user", "src": "local/dm",
                             "text": "晚上八点那个电话别忘了"}],
               "followups": [], "next_watermark": 1.0}
        doc = simulate.decide_policy(dig, self._scn(), 3)
        self.assertEqual(doc["new_followups"], [])
        self.assertEqual(doc["sends"], [])

    def _due(self, fid: int, sends: int) -> dict:
        return {"id": fid, "key": f"k{fid}", "kind": "health", "why": "care",
                "subject": "嗓子疼", "due": True, "held": False, "sends": sends}

    def test_never_sent_is_sent_and_recorded(self):
        dig = {"mode": "review", "messages": [], "next_watermark": 2.0,
               "followups": [self._due(1, 0)]}
        doc = simulate.decide_policy(dig, self._scn(), 4)
        self.assertEqual(len(doc["sends"]), 1)
        self.assertEqual(doc["sends"][0]["ids"], [1])
        self.assertTrue(doc["sends"][0]["text"].strip())
        # The DM is not the whole record: the audit trail carries an act_report,
        # the same line the real review writes, so a quiet replay can still be
        # read back.
        self.assertEqual(len(doc["decisions"]), 1)
        self.assertEqual(doc["decisions"][0]["action"], "act_report")
        self.assertEqual(doc["decisions"][0]["id"], 1)

    def test_sent_once_is_silent_and_snoozed(self):
        dig = {"mode": "review", "messages": [], "next_watermark": 2.0,
               "followups": [self._due(2, 1)]}
        doc = simulate.decide_policy(dig, self._scn(), 4)
        self.assertEqual(doc["sends"], [])
        self.assertEqual(len(doc["decisions"]), 1)
        d = doc["decisions"][0]
        self.assertEqual(d["action"], "silent")
        self.assertEqual(d["snooze"], "+1d")
        self.assertEqual(d["id"], 2)

    def test_sent_twice_is_closed(self):
        dig = {"mode": "review", "messages": [], "next_watermark": 2.0,
               "followups": [self._due(3, 2)]}
        doc = simulate.decide_policy(dig, self._scn(), 4)
        self.assertEqual(doc["sends"], [])
        self.assertEqual(doc["close"], [{"id": 3, "note": "asked twice"}])
        self.assertEqual(doc["decisions"][0]["action"], "silent")

    def test_held_item_is_left_alone(self):
        item = self._due(4, 0)
        item["held"] = True
        item["held_reason"] = "night"
        dig = {"mode": "review", "messages": [], "next_watermark": 2.0,
               "followups": [item]}
        doc = simulate.decide_policy(dig, self._scn(), 4)
        self.assertEqual(doc["sends"], [])
        self.assertEqual(doc["decisions"], [])
        self.assertTrue(doc["notes"])

    def test_at_most_three_ids_and_six_lines(self):
        items = [self._due(i, 0) for i in range(1, 8)]
        dig = {"mode": "review", "messages": [], "next_watermark": 2.0,
               "followups": items}
        doc = simulate.decide_policy(dig, self._scn(), 4)
        self.assertEqual(len(doc["sends"]), 1)
        send = doc["sends"][0]
        self.assertLessEqual(len(send["ids"]), simulate.MAX_SEND_IDS)
        self.assertLessEqual(simulate._nonblank(send["text"]), simulate.MAX_SEND_LINES)

    def test_template_comes_from_the_scenario(self):
        sc = base_scenario(templates={"care": "嗓子好点了吗？"})
        dig = {"mode": "review", "messages": [], "next_watermark": 2.0,
               "followups": [self._due(1, 0)]}
        send = simulate.decide_policy(dig, sc, 4)["sends"][0]
        self.assertIn("嗓子好点了吗", send["text"])

    def test_missing_template_is_content_free(self):
        # No template for this `why`: the line must be a bare "回访" about the
        # subject, never invented prose — the replay has no right to put words
        # in the owner's mouth.
        item = self._due(1, 0)
        item["why"] = "some-unknown-reason"
        dig = {"mode": "review", "messages": [], "next_watermark": 2.0,
               "followups": [item]}
        text = simulate.decide_policy(dig, self._scn(), 4)["sends"][0]["text"]
        self.assertIn("关于 嗓子疼 的回访", text)
        self.assertNotIn("后来怎么样", text)


def _send(at: float, ids=(1,), lines=1, shadow=False) -> dict:
    return {"at": at, "ids": list(ids), "text": "\n".join("line" for _ in range(lines)),
            "lines": lines, "shadow": shadow, "ok": True}


class AssertAllTest(unittest.TestCase):
    def test_night_delivery_is_a_violation(self):
        at = datetime.fromisoformat("2026-06-01T23:30:00+08:00").timestamp()
        st = state(steps=[{"wake": "review", "sends": [_send(at)]}])
        hits = [v for v in simulate.assert_all(st) if "夜间" in v]
        self.assertTrue(hits)

    def test_close_sends_are_a_violation(self):
        at = datetime.fromisoformat("2026-06-01T12:00:00+08:00").timestamp()
        st = state(steps=[{"wake": "review", "sends": [_send(at), _send(at + 80 * 60)]}])
        hits = [v for v in simulate.assert_all(st) if "分钟" in v]
        self.assertTrue(hits)

    def test_clean_day_passes(self):
        at = datetime.fromisoformat("2026-06-01T12:00:00+08:00").timestamp()
        st = state(steps=[{"wake": "quiet", "sends": []},
                         {"wake": "review", "sends": [_send(at)]}])
        self.assertEqual(simulate.assert_all(st), [])

    def test_watermark_may_not_move_backwards(self):
        st = state(steps=[], watermarks=[100.0, 90.0])
        self.assertTrue(simulate.assert_all(st))

    def test_one_followup_is_sent_once(self):
        at = datetime.fromisoformat("2026-06-01T12:00:00+08:00").timestamp()
        steps = [{"wake": "review", "sends": [_send(at, ids=(5,))]},
                 {"wake": "review", "sends": [_send(at + 3600, ids=(5,))]}]
        st = state(steps=steps)
        self.assertTrue(simulate.assert_all(st))

    def test_diary_daily_cap_and_append_only(self):
        at = datetime.fromisoformat("2026-06-01T12:00:00+08:00").timestamp()
        diary = {"2026-06-01": ["a", "ab", "abc", "abcd", "abcde", "abcdef", "abcdefg"]}
        st = state(steps=[{"wake": "review", "sends": [_send(at)]}], diary=diary)
        self.assertTrue(simulate.assert_all(st))


class EndToEndTest(unittest.TestCase):
    """One real run of the busy day: subprocess in, Markdown report and exit code out."""

    def _run(self, *extra: str):
        out = Path(tempfile.mkdtemp(prefix="ha-report-"))
        self.addCleanup(shutil.rmtree, out, True)
        env = {k: v for k, v in os.environ.items() if not k.startswith("AUTONOMY_")}
        env["AUTONOMY_TZ"] = "Asia/Shanghai"
        p = subprocess.run([sys.executable, str(SIMULATE), "--scenario", str(BUSY_DAY),
                           "--out", str(out / "report.md"), *extra],
                          capture_output=True, text=True, env=env, timeout=600)
        return p, out

    def test_busy_day_replays_clean(self):
        p, out = self._run()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        text = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("真发", text)
        self.assertIn("日记", text)
        self.assertIn("全部通过", text)
        # Two real sends is what this day has to show: the throat line and the
        # rescheduled interview, the second one waiting out the night window.
        self.assertGreaterEqual(text.count("## "), 2)

    def test_keep_leaves_the_home_behind(self):
        p, _ = self._run("--keep")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        home = None
        for line in p.stderr.splitlines():
            if line.startswith("home:"):
                home = Path(line.split(":", 1)[1].strip())
        self.assertIsNotNone(home, p.stderr)
        self.assertTrue(home.is_dir())
        shutil.rmtree(home, True)

    def test_default_cleanup_removes_the_home(self):
        p, _ = self._run()
        homes = [l for l in p.stderr.splitlines() if l.startswith("home:")]
        self.assertEqual(homes, [], "without --keep the temporary home must be gone")


class PopulateStateTest(unittest.TestCase):
    """The clock must gate message delivery: nothing readable before its own time."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="ha-pop-"))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.tz = simulate._zone("Asia/Shanghai")

    def _empty(self) -> None:
        """A state.db with the two tables and no messages yet."""
        c = sqlite3.connect(self.home / "state.db")
        c.executescript(
            "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, chat_type TEXT,"
            " title TEXT, user_id TEXT);"
            "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT,"
            " timestamp REAL, role TEXT, content TEXT);")
        c.commit()
        c.close()

    def _count(self) -> int:
        c = sqlite3.connect(self.home / "state.db")
        n = c.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        c.close()
        return n

    def test_message_not_visible_before_its_time(self):
        self._empty()
        events = base_scenario()["events"]
        before = simulate._when(events[0]["at"], 0.0, self.tz) - 600
        self.assertEqual(simulate.populate_state(self.home, events, self.tz, before), 0)
        self.assertEqual(self._count(), 0)

    def test_message_lands_when_the_clock_reaches_it(self):
        self._empty()
        events = base_scenario()["events"]
        at = simulate._when(events[0]["at"], 0.0, self.tz)
        self.assertEqual(simulate.populate_state(self.home, events, self.tz, at), 1)
        self.assertEqual(self._count(), 1)


class NoTestImportsTest(unittest.TestCase):
    """scripts/ must stay free of tests/: a plugin file cannot reach the suite."""

    def test_scripts_never_import_tests(self):
        for p in SCRIPTS.glob("*.py"):
            self.assertNotIn("from tests", p.read_text(encoding="utf-8"), str(p))
            self.assertNotIn("import tests", p.read_text(encoding="utf-8"), str(p))


if __name__ == "__main__":
    unittest.main()