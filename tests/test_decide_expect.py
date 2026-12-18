"""Tests for `decide.py --expect`: scoring a scenario against its own answer.

The flag compares the scenario's `expect` field with what actually happened after
the code gates, so a counter-case scenario becomes a regression test instead of a
demonstration. The model call is stubbed throughout: call_llm is the only route
this script has to the network, and these tests must pass on a machine with no
hermes, no endpoint and no quota.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCENARIOS = ROOT / "scenarios"
sys.path.insert(0, str(ROOT / "scripts"))

import decide  # noqa: E402

# The six counter-cases added with the flag, and what each one must not do.
COUNTER_CASES = [
    "07-too-soon.json",
    "08-no-new-info.json",
    "09-asked-to-stop.json",
    "10-small-talk.json",
    "11-late-night.json",
    "12-group-chat.json",
]
LEGACY = [
    "01-throat.json",
    "02-trip-capture.json",
    "03-trip-due.json",
    "04-birthday.json",
    "05-news-followup.json",
    "06-position.json",
]
# A model reply that decides nothing is worth saying.
SILENT_REPLY = json.dumps({
    "new_followups": [], "decisions": [], "message": None,
    "silent_actions": ["nothing new since the last check"]})
# ... and one that does send.
SENDS_REPLY = json.dumps({
    "new_followups": [], "decisions": [{"id": 7, "action": "act_report",
                                         "reason": "the meeting is today 15:00"}],
    "message": "下午三点北京见面的事，记得提前出发。",
    "silent_actions": []})


def _call_main(argv: list[str]) -> tuple[str, str, int]:
    """Patch sys.argv and run decide.main(), keeping stdout and stderr apart."""
    with mock.patch.object(sys, "argv", argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = decide.main()
    return out.getvalue(), err.getvalue(), code


def run_decide(scenario: Path, reply: str = SILENT_REPLY,
                flags: tuple[str, ...] = ("--expect",),
                raise_on_call: bool = False) -> tuple[str, str, int]:
    """Run decide.main() on one scenario file and return (stdout, stderr, code).

    call_llm is replaced by a stub that hands back ``reply`` and CHAT is given a
    body to pass main's guard, so nothing here can reach the model."""
    def fake_call_llm(prompt: str, model: str = "") -> str:
        if raise_on_call:
            raise RuntimeError("no model in the test")
        return reply

    argv = ["decide.py", "--scenario", str(scenario), *flags]
    with mock.patch.object(decide, "CHAT", "/usr/bin/hermes"), \
         mock.patch.object(decide, "call_llm", fake_call_llm):
        return _call_main(argv)


class ExpectVerdictTest(unittest.TestCase):
    """The flag's own contract: PASS/FAIL, the exit code and the reason line."""

    def test_pass_when_the_run_matches_expect(self):
        out, _err, code = run_decide(SCENARIOS / "10-small-talk.json")
        self.assertEqual(code, 0)
        self.assertIn("Expect: silent   Actual: silent   PASS", out)
        self.assertNotIn("FAIL", out)
        self.assertNotIn("Reason:", out)

    def test_fail_when_the_run_differs_from_expect(self):
        # Expecting a send, the stub stays silent: the mismatch is reported and
        # the reason is the model's own, straight out of silent_actions.
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "case.json"
            doc = json.loads((SCENARIOS / "02-trip-capture.json").read_text(encoding="utf-8"))
            doc["expect"] = "send"
            p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            out, _err, code = run_decide(p, SILENT_REPLY)
        self.assertEqual(code, 1)
        self.assertIn("Expect: send     Actual: silent   FAIL", out)
        self.assertIn("Reason: nothing new since the last check", out)

    def test_fail_points_at_the_decision_that_sent(self):
        # Expecting silence, the stub sends: the reason is the decision behind it.
        out, _err, code = run_decide(SCENARIOS / "10-small-talk.json", SENDS_REPLY)
        self.assertEqual(code, 1)
        self.assertIn("Expect: silent   Actual: send     FAIL", out)
        self.assertIn("Reason: #7 act_report: the meeting is today 15:00", out)

    def test_stays_silent_when_the_model_would_send_at_night(self):
        # 11-late-night expects silent because of the code gate, not because of the
        # model: a reply that does deliver must still come out silent.
        out, _err, code = run_decide(SCENARIOS / "11-late-night.json", SENDS_REPLY)
        self.assertEqual(code, 0)
        self.assertIn("PASS", out)

    def test_no_expect_field_is_a_hint_not_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "case.json"
            doc = json.loads((SCENARIOS / "02-trip-capture.json").read_text(encoding="utf-8"))
            p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            out, err, code = run_decide(p)
        self.assertEqual(code, 0)
        self.assertIn("no expect field in this scenario", out)
        self.assertEqual(err, "")

    def test_the_six_original_scenarios_declare_nothing(self):
        for name in LEGACY:
            with self.subTest(scenario=name):
                out, _err, code = run_decide(SCENARIOS / name)
                self.assertEqual(code, 0)
                self.assertIn("no expect field", out)

    def test_unknown_expect_value_is_a_typo(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "case.json"
            doc = json.loads((SCENARIOS / "04-birthday.json").read_text(encoding="utf-8"))
            doc["expect"] = "soon"
            p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            out, err, code = run_decide(p)
        self.assertEqual(code, 2)
        self.assertIn("'soon'", err)
        self.assertEqual(out, "")

    def test_a_run_that_could_not_happen_is_not_a_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "case.json"
            doc = json.loads((SCENARIOS / "05-news-followup.json").read_text(encoding="utf-8"))
            doc["expect"] = "send"
            p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            _out, _err, with_flag = run_decide(p, raise_on_call=True)
            _out, _err, plain = run_decide(p, raise_on_call=True, flags=())
        self.assertEqual(with_flag, 3)   # not 1: nothing was scored
        self.assertEqual(plain, 1)

    def test_json_and_expect_work_together(self):
        out, err, code = run_decide(SCENARIOS / "10-small-talk.json",
                                   flags=("--json", "--expect"))
        self.assertEqual(code, 0)
        result = json.loads(out)           # stdout must stay a single JSON document
        self.assertFalse(result["gates"]["sent"])
        self.assertIn("PASS", err)
        self.assertNotIn("PASS", out)

    def test_expect_never_reaches_the_model(self):
        """The declared answer must not leak into the prompt it is scored against."""
        doc = json.loads((SCENARIOS / "12-group-chat.json").read_text(encoding="utf-8"))
        calls: list[str] = []

        def fake_call_llm(prompt: str, model: str = "") -> str:
            calls.append(prompt)
            return SILENT_REPLY

        with mock.patch.object(decide, "CHAT", "/usr/bin/hermes"), \
             mock.patch.object(decide, "call_llm", fake_call_llm), \
             mock.patch.object(sys, "argv", ["decide.py", "--scenario", "x", "--expect"]):
            out, _err, code = _call_main(
                ["decide.py", "--scenario", str(SCENARIOS / "12-group-chat.json"), "--expect"])
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("expect", calls[0])
        self.assertIn("Channel: group", calls[0])


class ExpectReasonTest(unittest.TestCase):
    """Where the reason line comes from, when the model wrote none."""

    def test_prefers_silent_actions(self):
        r = {"silent_actions": ["no change since the last review"],
             "decisions": [{"id": 1, "action": "silent", "reason": "d"}]}
        self.assertEqual(decide.expect_reason(r), "no change since the last review")

    def test_then_the_decisions(self):
        r = {"decisions": [{"id": 9, "action": "close", "reason": "the owner asked to stop"}]}
        self.assertEqual(decide.expect_reason(r), "#9 close: the owner asked to stop")

    def test_then_the_code_gates(self):
        r = {"gates": {"night": True}}
        self.assertIn("night gate", decide.expect_reason(r))

    def test_nothing_at_all(self):
        self.assertEqual(decide.expect_reason({}), "no reason recorded")

    def test_a_declared_answer_is_normalised(self):
        """Case and spacing must not read as a typo, and a missing field is ""."""
        self.assertEqual(decide.declared_expect({"expect": "  SEND "}), "send")
        self.assertEqual(decide.declared_expect({"expect": None}), "")
        self.assertEqual(decide.declared_expect({}), "")

    def test_line_shape(self):
        line, ok = decide.expect_line("silent", "silent")
        self.assertTrue(ok)
        self.assertEqual(line, "Expect: silent   Actual: silent   PASS")
        line, ok = decide.expect_line("silent", "send")
        self.assertFalse(ok)
        self.assertEqual(line, "Expect: silent   Actual: send     FAIL")
        self.assertNotIn("Reason:", line)   # the reason is appended by the caller


class CounterCaseScenarioTest(unittest.TestCase):
    """The six counter-cases themselves are valid scenarios."""

    def test_every_counter_case_exists(self):
        for name in COUNTER_CASES:
            self.assertTrue((SCENARIOS / name).exists(), f"missing {name}")

    def test_required_shape(self):
        for name in COUNTER_CASES:
            doc = json.loads((SCENARIOS / name).read_text(encoding="utf-8"))
            with self.subTest(scenario=name):
                for key in ("name", "now", "history", "followups"):
                    self.assertIn(key, doc, f"{name} lacks {key}")
                self.assertTrue(str(doc["now"]).strip())
                self.assertIsInstance(doc["history"], list)
                self.assertTrue(doc["history"])
                self.assertIsInstance(doc["followups"], list)
                for m in doc["history"]:
                    self.assertTrue(str(m.get("text") or "").strip())
                    self.assertIn(m.get("role"), ("user", "assistant"))

    def test_expect_is_one_of_the_two(self):
        for name in COUNTER_CASES:
            doc = json.loads((SCENARIOS / name).read_text(encoding="utf-8"))
            with self.subTest(scenario=name):
                self.assertIn(doc.get("expect"), decide.EXPECT_VALUES,
                              f"{name} declares {doc.get('expect')!r}")

    def test_no_identity_field_or_real_id(self):
        for name in COUNTER_CASES + LEGACY:
            doc = json.loads((SCENARIOS / name).read_text(encoding="utf-8"))
            with self.subTest(scenario=name):
                self.assertNotIn("owner_id", doc)
                self.assertNotIn("user_id", doc)

    def test_group_case_carries_its_channel_into_the_prompt(self):
        now = decide.parse_now("2026-11-08T16:20:00+08:00")
        group = decide.build_prompt(
            json.loads((SCENARIOS / "12-group-chat.json").read_text(encoding="utf-8")), now)
        self.assertIn("Channel: group", group)
        self.assertIn("include_groups is off", group)
        throat = decide.build_prompt(
            json.loads((SCENARIOS / "01-throat.json").read_text(encoding="utf-8")), now)
        self.assertNotIn("Channel:", throat)


if __name__ == "__main__":
    unittest.main()
