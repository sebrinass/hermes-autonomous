"""`remind --told`: a job that has already spoken must spend one send of its promise.

The gap this closes: a reminder job sends its own message (a cron reply, a line a
script printed) and *then* registers the item. Without `--told` the board thinks
nothing has been said, so a `notice` is due again two hours later and a `reminder`
gets two more questions on top of the original message 鈥?the promise quietly
becomes a prompt again, which is the one thing it must never be.

`--told` is opt-in because the opposite mistake is worse: counting a message that
never went out would spend a promise the owner never got to hear.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from test_followups import FOLLOWUPS, Home  # noqa: E402


class Told(Home):
    def setUp(self):
        super().setUp()
        self.setup_owner()

    def remind(self, *args: str, ok: bool = True):
        # Registered for right now unless the caller says when, so "not due" can
        # only mean the promise, never the clock.
        when = () if "--at" in args else ("--at", "now")
        return self.fu("remind", *args, *when, ok=ok)

    def item(self, key: str):
        return self.db().execute("SELECT * FROM followups WHERE key=?", (key,)).fetchone()

    def digest_item(self, key: str) -> dict:
        return next(f for f in json.loads(self.fu("digest").stdout)["followups"]
                    if f["key"] == key)

    def due(self, key: str) -> bool:
        return self.digest_item(key)["due"]


class ToldSpendsOneSend(Told):
    """--told records the message the job already delivered, exactly once."""

    def test_it_counts_as_the_first_send(self):
        self.remind("--key", "a", "--subject", "morning run", "--told")
        row = self.item("a")
        self.assertEqual(row["sends"], 1)
        self.assertIsNotNone(row["sent_at"])
        self.assertEqual(row["sent_text"], "morning run")
        self.assertEqual(row["checks"], 1)

    def test_text_overrides_the_subject(self):
        self.remind("--key", "b", "--subject", "morning run", "--told",
                    "--text", "time for your run")
        self.assertEqual(self.item("b")["sent_text"], "time for your run")

    def test_a_notice_told_once_is_never_due_again(self):
        self.remind("--key", "c", "--subject", "the code", "--contract", "notice",
                    "--told")
        item = self.digest_item("c")
        self.assertEqual(item["sends"], 1)
        self.assertFalse(item["due"])

    def test_a_notice_told_once_refuses_a_send(self):
        self.remind("--key", "e", "--subject", "the code", "--contract", "notice",
                    "--told")
        fid = self.item("e")["id"]
        out = json.loads(self.fu("send", "--ids", str(fid), stdin="still good\n",
                               ok=False).stdout)
        self.assertEqual((out["ok"], out["refused"]), (False, "not_due"))


class NotToldByDefault(Told):
    """Without --told the board assumes nothing was said: a job may only record intent."""

    def test_sends_stays_zero(self):
        self.remind("--key", "f", "--subject", "morning run")
        row = self.item("f")
        self.assertEqual(row["sends"], 0)
        self.assertIsNone(row["sent_at"])
        self.assertEqual(row["sent_text"], "")

    def test_a_notice_owes_its_one_telling(self):
        self.remind("--key", "g", "--subject", "the code", "--contract", "notice")
        item = self.digest_item("g")
        self.assertEqual(item["sends"], 0)
        self.assertTrue(item["due"])


class ToldIsIdempotent(Told):
    """Re-registering the same key must not inflate the count.

    A job that retries, or a run that registers twice, would otherwise spend a
    promise it never used and silence an item the owner still needs to hear.
    """

    def test_the_second_told_call_does_not_count_again(self):
        self.remind("--key", "h", "--subject", "morning run", "--told")
        self.remind("--key", "h", "--subject", "morning run", "--told")
        self.assertEqual(self.item("h")["sends"], 1)

    def test_told_after_a_send_keeps_the_later_state(self):
        fid = self.add("i", why="care", revisit="-1h")
        self.fu("send", "--ids", str(fid), stdin="how did it go?\n")
        before = self.item("i")
        self.remind("--key", "i", "--subject", "morning run", "--told")
        after = self.item("i")
        self.assertEqual(after["sends"], before["sends"], "a real send is not re-counted")
        self.assertEqual(after["sent_text"], before["sent_text"],
                         "the text actually sent is what the next review compares against")

    def test_the_contract_still_moves_with_the_key(self):
        self.remind("--key", "j", "--subject", "x", "--contract", "reminder", "--told")
        self.remind("--key", "j", "--subject", "x", "--contract", "notice")
        row = self.item("j")
        self.assertEqual(row["contract"], "notice")
        self.assertEqual(row["sends"], 1, "changing the promise does not reset its history")


class ToldAndTheGateAgree(Told):
    """The whole point: after --told, the code and the promise say the same thing."""

    def test_the_cap_the_readme_promises_is_what_happens(self):
        self.remind("--key", "k", "--subject", "the code", "--contract", "notice",
                    "--told")
        self.remind("--key", "l", "--subject", "morning run", "--contract", "reminder",
                    "--told", "--at", "+2h")
        d = json.loads(self.fu("digest").stdout)
        by_key = {f["key"]: f for f in d["followups"]}
        self.assertFalse(by_key["k"]["due"], "a notice told once is finished")
        self.assertEqual(by_key["l"]["sends"], 1, "a reminder told once owes one question")
        self.assertFalse(by_key["l"]["due"], "and that question is scheduled for +2h")

    def test_the_one_question_arrives_on_time(self):
        """Walk the clock past the revisit: the reminder comes due once, then never again."""
        self.remind("--key", "m", "--subject", "morning run", "--contract", "reminder",
                    "--told", "--at", "+2h")

        # The zone the board actually reads: AUTONOMY_TZ, then settings.timezone,
        # then the host. A spec in any other zone would be read as a different
        # instant and the test would fail for a reason that has nothing to do with
        # the promise.
        settings = json.loads((self.home / "plugin-data" / "hermes-autonomous" /
                               "settings.json").read_text())
        zone = self.env.get("AUTONOMY_TZ") or settings.get("timezone") or "UTC"

        def env_at(seconds: float) -> dict:
            from datetime import datetime, timedelta
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(zone)
            return {**self.env,
                    "AUTONOMY_FAKE_NOW": (datetime.now(tz) + timedelta(seconds=seconds)).isoformat()}

        def run(env, *args: str, stdin: str | None = None):
            return subprocess.run([sys.executable, str(FOLLOWUPS), *args], input=stdin,
                                  capture_output=True, text=True, env=env, timeout=30)

        # A minute past the revisit, so the assertion is about the promise and not
        # about two clocks agreeing to the microsecond.
        env = env_at(2 * 3600 + 60)
        item = next(f for f in json.loads(run(env, "digest").stdout)["followups"]
                    if f["key"] == "m")
        self.assertTrue(item["due"], "two hours later the one question is owed")

        out = json.loads(run(env, "send", "--ids", str(item["id"]),
                             stdin="did the run happen?\n").stdout)
        self.assertTrue(out["ok"], out)

        # At the next revisit it is capped: the question was the second send.
        item = next(f for f in json.loads(run(env_at(3 * 86400), "digest").stdout)["followups"]
                    if f["key"] == "m")
        self.assertEqual(item["sends"], 2)
        self.assertFalse(item["due"], "the promise is spent")



if __name__ == "__main__":
    unittest.main()
