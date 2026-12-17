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
SCEN_DIR = Path(__file__).resolve().parent.parent / "scenarios" / "sim"
BUSY_DAY = SCEN_DIR / "busy-day.json"
QUIET_WEEK = SCEN_DIR / "quiet-week.json"
NIGHT_MORNING = SCEN_DIR / "night-and-morning.json"
MULTI_CHANNEL = SCEN_DIR / "multi-channel.json"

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

    def _refused(self, sc: dict) -> str:
        with tempfile.TemporaryDirectory() as td:
            p = write_scenario(Path(td), sc)
            with self.assertRaises(simulate.ScenarioError) as ctx:
                simulate.load_scenario(p)
        return str(ctx.exception)

    def test_a_rule_without_a_match_is_refused(self):
        sc = base_scenario(followups_rules=[{"why": "care", "kind": "health"}])
        self.assertIn("match", self._refused(sc))

    def test_a_blank_match_is_refused(self):
        sc = base_scenario(followups_rules=[{"match": "   ", "why": "care"}])
        self.assertIn("followups_rules[0]", self._refused(sc))

    def test_a_rule_never_books_and_so_is_named(self):
        """The reason for the check: a matchless rule passes every assertion."""
        sc = base_scenario(followups_rules=[{"match": "", "why": "care"}])
        self.assertIn("book nothing", self._refused(sc))

    def test_an_unknown_expect_key_is_refused(self):
        sc = base_scenario(expect={"max_sends": 1, "min_diary": 0})
        self.assertIn("min_diary", self._refused(sc))

    def test_a_negative_expect_value_is_refused(self):
        sc = base_scenario(expect={"max_sends": -1})
        self.assertIn("non-negative", self._refused(sc))

    def test_an_expect_that_is_not_an_object_is_refused(self):
        sc = base_scenario(expect="quiet")
        self.assertIn("expect", self._refused(sc))

    def test_a_silence_without_a_time_is_refused(self):
        sc = base_scenario(silence=[{"for": "2d", "source": "owner"}])
        self.assertIn("silence[0]", self._refused(sc))

    def test_a_scripted_silence_loads(self):
        sc = base_scenario(silence=[{"at": "2026-06-01T09:00:00+08:00",
                                      "for": "2d", "source": "owner",
                                      "reason": "出差"}])
        with tempfile.TemporaryDirectory() as td:
            sc = simulate.load_scenario(write_scenario(Path(td), sc))
        self.assertEqual(len(sc["silence"]), 1)

    def test_an_event_from_a_stranger_is_refused(self):
        """The board never reads an identity outside owner_ids, so the replay would
        report silence where the scenario meant a message to land."""
        sc = base_scenario(events=[{"at": "2026-06-01T09:10:00+08:00", "source": "qqbot",
                                     "user_id": "qq_uin_0000", "text": "帮我记一下"}])
        self.assertIn("qq_uin_0000", self._refused(sc))

    def test_a_group_message_must_expect_nothing(self):
        sc = base_scenario(events=[{"at": "2026-06-01T09:10:00+08:00", "source": "weixin",
                                     "user_id": OWNER, "chat_type": "group",
                                     "text": "群里的事"}])
        self.assertIn("group", self._refused(sc))

    def test_an_event_without_a_time_is_refused(self):
        sc = base_scenario(events=[{"source": "weixin", "user_id": OWNER, "text": "嗨"}])
        self.assertIn("events[0]", self._refused(sc))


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


NOW = "2026-06-01T12:00:00+08:00"
NOW_TS = datetime.fromisoformat(NOW).timestamp()


def _seen_ok(scenario: dict | None = None) -> list[dict]:
    """A step's `seen` for a scenario whose events the digest really read: the
    channel rule takes its truth from the scenario, so a synthetic step has to say
    where each event went."""
    sc = scenario or base_scenario()
    return [{"src": f"{e['source']}/dm", "text": e["text"]} for e in sc["events"]
            if e.get("expect_seen", True) is not False]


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
        st = state(steps=[{"wake": "quiet", "sends": [], "seen": _seen_ok()},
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


def _window(at: str, until: str, source: str = "owner") -> dict:
    """One scripted silence window, in the shape the runner records on a step."""
    return {"at": datetime.fromisoformat(at).timestamp(),
            "until": datetime.fromisoformat(until).timestamp(),
            "source": source, "reason": ""}


class SilenceAssertionTest(unittest.TestCase):
    """A silence window must hold every delivery, from whichever source it came."""

    NOON = "2026-06-01T12:00:00+08:00"
    START, END = "2026-06-01T09:00:00+08:00", "2026-06-02T09:00:00+08:00"

    def test_send_inside_a_silence_window_is_a_violation(self):
        st = state(steps=[{"wake": "review", "sends": [_send(NOW_TS)],
                           "silence_set": [_window(self.START, self.END)]}])
        hits = [v for v in simulate.assert_all(st) if "静默" in v]
        self.assertTrue(hits, simulate.assert_all(st))
        # The rule names itself in the report, not just in the violation text.
        self.assertIn("静默窗口", dict(simulate.assertion_groups(st)))

    def test_send_after_the_window_is_clean(self):
        at = datetime.fromisoformat("2026-06-02T10:00:00+08:00").timestamp()
        st = state(steps=[{"wake": "review", "sends": [_send(at)],
                           "silence_set": [_window(self.START, self.END)],
                           "seen": _seen_ok()}])
        self.assertEqual(simulate.assert_all(st), [])

    def test_digest_said_silenced_but_a_send_went_out(self):
        """The owner-source window may never have been recorded, but the gate
        said so on the step that delivered anyway."""
        st = state(steps=[{"wake": "review", "sends": [_send(NOW_TS)],
                           "silenced": True, "silence_set": []}])
        self.assertTrue([v for v in simulate.assert_all(st) if "静默" in v])

    def test_owner_silence_cannot_be_answered_by_a_model_source(self):
        st = state(steps=[{"wake": "review", "sends": [_send(NOW_TS)],
                           "silence_set": [_window(self.START, self.END, "owner")]}])
        self.assertTrue(simulate.assert_all(st))


def _contract_steps(contract: str, why: str, n: int, fid: int = 7) -> list[dict]:
    """n delivered DMs for one item that the digests knew as this contract."""
    return [{"wake": "review", "sends": [_send(NOW_TS + i * 95 * 60, ids=(fid,))],
             "items": {str(fid): {"why": why, "contract": contract}}}
            for i in range(n)]


class ContractAssertionTest(unittest.TestCase):
    """notice once, reminder twice, care twice; open promises nothing at all."""

    def _sends(self, recs):
        return [s for r in recs for s in r["sends"] if s.get("ok")]

    def test_notice_sent_twice_is_a_violation(self):
        recs = _contract_steps("notice", "utility", 2)
        self.assertTrue(simulate._contract_violations(state(steps=recs),
                                                      self._sends(recs)))

    def test_notice_sent_once_is_fine(self):
        recs = _contract_steps("notice", "utility", 1)
        self.assertEqual(simulate._contract_violations(state(steps=recs),
                                                      self._sends(recs)), [])

    def test_reminder_sent_thrice_is_a_violation(self):
        recs = _contract_steps("reminder", "utility", 3)
        self.assertTrue(simulate._contract_violations(state(steps=recs),
                                                      self._sends(recs)))

    def test_care_caps_at_two_even_when_open(self):
        recs = _contract_steps("open", "care", 3)
        self.assertTrue(simulate._contract_violations(state(steps=recs),
                                                      self._sends(recs)))

    def test_open_with_a_non_care_why_never_caps(self):
        recs = _contract_steps("open", "utility", 5)
        self.assertEqual(simulate._contract_violations(state(steps=recs),
                                                       self._sends(recs)), [])

    def test_contract_is_reported_through_assert_all(self):
        recs = _contract_steps("notice", "utility", 2)
        self.assertIn("到期契约", dict(simulate.assertion_groups(state(steps=recs))))


def _seen(rec_text_srcs: list[tuple[str, str]]) -> dict:
    return {"wake": "review", "sends": [],
            "seen": [{"src": s, "text": t} for s, t in rec_text_srcs]}


class ChannelAssertionTest(unittest.TestCase):
    """Every owner message reaches the digest exactly once — and nothing else."""

    def test_a_channel_the_digest_never_saw_is_a_violation(self):
        st = state(steps=[_seen([("qqbot/dm", "周会改到周四下午三点了")])])
        hits = [v for v in simulate.assert_all(st) if "没进 digest" in v]
        self.assertTrue(hits, simulate.assert_all(st))

    def test_every_event_seen_is_clean(self):
        sc = base_scenario()
        seen = [{"src": "weixin/dm", "text": sc["events"][0]["text"]}]
        st = state(scenario=sc, steps=[{"wake": "review", "sends": [], "seen": seen}])
        self.assertEqual(simulate.assert_all(st), [])

    def test_the_same_message_read_twice_is_a_violation(self):
        sc = base_scenario()
        t = sc["events"][0]["text"]
        rec = _seen([("weixin/dm", t), ("weixin/dm", t)])
        st = state(scenario=sc, steps=[rec])
        self.assertTrue([v for v in simulate.assert_all(st) if "2 次" in v])

    def test_a_message_marked_expect_seen_false_must_not_arrive(self):
        sc = base_scenario(events=[{"at": "2026-06-01T09:10:00+08:00",
                                    "source": "weixin", "user_id": OWNER,
                                    "chat_type": "group", "expect_seen": False,
                                    "text": "群里聊的另一件事"}])
        rec = _seen([("weixin/group", "群里聊的另一件事")])
        st = state(scenario=sc, steps=[rec])
        self.assertTrue([v for v in simulate.assert_all(st) if "不该进 digest" in v])

    def test_channel_coverage_is_reported_as_a_rule(self):
        self.assertIn("渠道覆盖", dict(simulate.assertion_groups(state())))


class ExpectAssertionTest(unittest.TestCase):
    """The scenario's own bar for the week it exists to prove."""

    def test_too_many_sends_breaks_max_sends(self):
        sc = base_scenario(expect={"max_sends": 1})
        at = datetime.fromisoformat(NOW).timestamp()
        st = state(scenario=sc,
                    steps=[{"wake": "review", "sends": [_send(at), _send(at + 95 * 60)]}])
        self.assertTrue([v for v in simulate.assert_all(st) if "真发" in v])

    def test_min_holds_is_satisfied_by_held_wakes(self):
        sc = base_scenario(expect={"min_holds": 2})
        st = state(scenario=sc, steps=[{"wake": "held night", "sends": [],
                                             "seen": _seen_ok(sc)},
                                           {"wake": "held night", "sends": []}])
        self.assertEqual(simulate.assert_all(st), [])

    def test_missing_holds_break_min_holds(self):
        sc = base_scenario(expect={"min_holds": 2})
        st = state(scenario=sc, steps=[{"wake": "quiet", "sends": []}])
        self.assertTrue(simulate.assert_all(st))

    def test_max_followups_counts_added_items(self):
        sc = base_scenario(expect={"max_followups": 1})
        st = state(scenario=sc, steps=[{"wake": "capture", "added": 2, "sends": []}])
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
        # One real send is what this day shows: the rescheduled interview. The throat
        # item comes due in the night window, so it waits past the one-day replay.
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


class ScenarioReplayTest(unittest.TestCase):
    """The three added scenarios, each replayed end to end through a subprocess."""

    def _run(self, scenario: Path, timeout: int = 1800):
        out = Path(tempfile.mkdtemp(prefix="ha-report-"))
        self.addCleanup(shutil.rmtree, out, True)
        env = {k: v for k, v in os.environ.items() if not k.startswith("AUTONOMY_")}
        env["AUTONOMY_TZ"] = "Asia/Shanghai"
        p = subprocess.run([sys.executable, str(SIMULATE), "--scenario", str(scenario),
                           "--out", str(out / "report.md")],
                          capture_output=True, text=True, env=env, timeout=timeout)
        return p, out

    def _report(self, scenario: Path, timeout: int = 1800) -> str:
        p, out = self._run(scenario, timeout)
        self.assertEqual(p.returncode, 0, p.stdout[-4000:] + p.stderr)
        text = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("全部通过", text)
        return text

    def test_quiet_week_speaks_at_most_once(self):
        text = self._report(QUIET_WEEK)
        self.assertIn("真发总数：**1**", text)
        # The whole week is one silence window that swallowed a due revisit.
        self.assertIn("静默窗口：1 个", text)
        # ...and it is not a scripted window nobody applied: the held steps name it.
        self.assertIn("`silenced`", text)
        self.assertNotIn("静默没有生效", text)

    def test_night_and_morning_waits_for_the_morning(self):
        text = self._report(NIGHT_MORNING)
        self.assertIn("真发总数：**1**", text)
        self.assertIn("新增跟进项：2", text)
        self.assertNotIn("夜间投递", text)
        # Both items come due in the night and only go out after 08:00.
        self.assertIn("`night`", text)

    def test_multi_channel_merges_into_one_followup(self):
        text = self._report(MULTI_CHANNEL)
        self.assertIn("真发总数：**1**", text)
        self.assertIn("新增跟进项：1", text)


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