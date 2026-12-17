"""The reminder echo, at the point where it is enforced: DUE_SQL.

The owner asked for reminder jobs that "come back and ask once", so the cap
cannot live in prompts/review.md: the model decides whether a question is worth
asking, code decides whether any question may still go out. kind='reminder' and
why='care' rows stop being due once sends has reached 2, and nothing else about
due changes. Every test drives the real CLI through a subprocess, the way cron
does, and reads the digest the review agent reads.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import followups  # noqa: E402
from test_followups import Home  # noqa: E402


class ReminderDue(Home):
    """DUE_SQL decides whether a question may still go out at all.

    Every fixture row has already come up: revisit_at is in the past, and the
    last send happened before it came up, so the sent_at < revisit_at half of
    the predicate cannot be what decides. Only the new half may decide."""

    def setUp(self):
        super().setUp()
        self.setup_owner()

    # -- helpers ---------------------------------------------------------------

    def row(self, key: str, kind: str, why: str, sends: int,
            *, sent_ago: int = 7200, revisit_ago: int = 1800) -> int:
        c = self.db()
        c.execute(
            "INSERT INTO followups(key,kind,why,subject,hint,revisit_at,status,"
            "sent_at,sends,sent_text,outcome) "
            "VALUES(?,?,?,?,?,?,'active',?,?,?,?)",
            (key, kind, why, key, "ask once", time.time() - revisit_ago,
             time.time() - sent_ago, sends, "already asked", None))
        c.commit()
        return c.execute("SELECT id FROM followups WHERE key=?", (key,)).fetchone()[0]

    def digest(self) -> dict:
        return json.loads(self.fu("digest").stdout)

    def due_ids(self, d: dict) -> list[int]:
        return [f["id"] for f in d["followups"] if f["due"]]

    def sendable_ids(self, d: dict) -> list[int]:
        return [f["id"] for f in d["followups"] if f["due"] and not f["held"]]

    def not_due(self, d: dict, fid: int) -> None:
        """Out of the gate altogether: not due and not merely held back."""
        self.assertNotIn(fid, self.due_ids(d))
        item = next((f for f in d["followups"] if f["id"] == fid), None)
        if item is not None:  # the board still lists it, just not as due
            self.assertFalse(item["due"])
            self.assertFalse(item["held"])
            self.assertIsNone(item["held_reason"])


class DueSqlShape(ReminderDue):
    """The predicate is one string both callers read, so it must stay one string."""

    def test_one_placeholder_for_both_readers(self):
        # send_gate passes one timestamp; the `due` command passes its own. A
        # positional ? would silently bind to the wrong argument in one of them.
        self.assertEqual(followups.DUE_SQL.count(":ts"), 1)
        self.assertNotIn("?", followups.DUE_SQL)


class ReminderCap(ReminderDue):
    """kind='reminder': one question, then the row is not due any more."""

    def test_first_question_is_still_due(self):
        fid = self.row("exercise", "reminder", "care", 1)
        d = self.digest()
        self.assertIn(fid, self.due_ids(d))
        self.assertIn(fid, self.sendable_ids(d))

    def test_second_question_is_not_due(self):
        self.not_due(self.digest(), self.row("exercise", "reminder", "care", 2))

    def test_capped_row_is_refused_as_not_due(self):
        # The gate must name the reason: not cooling or night, but "not due".
        fid = self.row("exercise", "reminder", "care", 2)
        out = json.loads(self.fu("send", "--ids", str(fid), stdin="did you do it?\n",
                               ok=False).stdout)
        self.assertEqual((out["ok"], out["refused"]), (False, "not_due"))


class CareCap(ReminderDue):
    """why='care': the same cap on the category rather than the kind.

    Two rounds at most — ask once the first day, once more, then close — and the
    code says so, matching prompts/review.md §3 rule 0 rather than trusting it."""

    def test_first_question_is_still_due(self):
        fid = self.row("throat", "k", "care", 1)
        d = self.digest()
        self.assertIn(fid, self.due_ids(d))
        self.assertIn(fid, self.sendable_ids(d))

    def test_second_question_is_not_due(self):
        self.not_due(self.digest(), self.row("throat", "k", "care", 2))


class NoticeToldOnce(ReminderDue):
    """A notice is told once: a code, a price, a forecast is worth saying, not asking.

    review.md already tells the model to close a notice when the event is over, but
    the code cannot see "the event is over" — sent_at always sits earlier than the
    revisit_at recorded with it, so before this rule a notice came due again on its
    next revisit and could be re-sent. `sends >= 1` is the whole rule."""

    def test_notice_sent_once_is_not_due(self):
        fid = self.row("redeem-code", "notice", "utility", 1)
        d = self.digest()
        self.assertNotIn(fid, self.due_ids(d))
        self.assertNotIn(fid, self.sendable_ids(d))

    def test_notice_never_sent_is_due(self):
        fid = self.row("redeem-code", "notice", "utility", 0)
        self.assertIn(fid, self.due_ids(self.digest()))

    def test_notice_send_is_refused_after_the_first(self):
        fid = self.row("redeem-code", "notice", "utility", 1)
        out = json.loads(self.fu("send", "--ids", str(fid),
                               stdin="the code is still good until sunday\n",
                               ok=False).stdout)
        self.assertEqual((out["ok"], out.get("refused")), (False, "not_due"))

    def test_notice_however_many_sends_is_never_due(self):
        fid = self.row("redeem-code", "notice", "utility", 3)
        self.assertNotIn(fid, self.due_ids(self.digest()))

    def test_a_notice_why_other_than_utility_is_still_capped(self):
        # The rule keys on kind, not on why: a care-flavoured notice is still a notice.
        fid = self.row("parcel", "notice", "care", 1)
        self.assertNotIn(fid, self.due_ids(self.digest()))


class EverythingElseUnchanged(ReminderDue):
    """Rows outside the cap keep the old behaviour: sends is not a gate for them."""

    def test_health_many_sends_is_still_due(self):
        self.assertIn(self.row("checkup", "health", "utility", 5),
                      self.due_ids(self.digest()))

    def test_curiosity_many_sends_is_still_due(self):
        self.assertIn(self.row("floor", "asset", "curiosity", 7),
                      self.due_ids(self.digest()))

    def test_risk_many_sends_is_still_due(self):
        self.assertIn(self.row("deadline", "k", "risk", 4),
                      self.due_ids(self.digest()))

    def test_cap_keys_on_why_not_on_a_kind_named_care(self):
        fid = self.row("deadline", "care", "utility", 3)
        self.assertIn(fid, self.due_ids(self.digest()))


class DueAgreement(ReminderDue):
    """One definition of due: cmd_due and send_gate must name the same rows.

    Both read DUE_SQL, one from the `due` command and one through send_gate().
    If they drift, the owner's `followups due` and the wake line disagree about
    what is due."""

    def test_due_command_and_gate_agree(self):
        capped = self.row("exercise", "reminder", "care", 2)   # the reminder cap
        open_r = self.row("yoga", "reminder", "care", 1)       # still one question away
        told = self.row("redeem", "notice", "utility", 3)      # told once, told for good
        c = self.db()
        # Sent after it last came up: the sent_at < revisit_at half excludes it,
        # and the two readers must agree on excluding it too.
        c.execute(
            "INSERT INTO followups(key,kind,why,subject,hint,revisit_at,status,"
            "sent_at,sends,sent_text,outcome) "
            "VALUES(?,?,?,?,?,?,'active',?,?,?,?)",
            ("rain", "k", "utility", "rain", "told", time.time() - 3600,
             time.time() - 60, 1, "rained", None))
        c.commit()
        sent = c.execute("SELECT id FROM followups WHERE key='rain'").fetchone()[0]

        gate = followups.send_gate(c)
        via_gate = {*gate["sendable"], *gate["held"]}
        listed = {r["id"] for r in json.loads(self.fu("due").stdout)}
        self.assertEqual(listed, via_gate)

        self.assertNotIn(capped, listed)
        self.assertNotIn(told, listed)
        self.assertNotIn(sent, listed)
        self.assertIn(open_r, listed)


if __name__ == "__main__":
    unittest.main()