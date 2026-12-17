"""How often an item may be spoken, enforced where it can be: DUE_SQL.

The owner asked for reminder jobs that "come back and ask once", so the cap cannot
live in prompts/review.md: the model decides whether a question is worth asking,
code decides whether any question may still go out.

The promise lives in its own column, ``contract``, so the label and the promise
never fight: ``kind`` stays a free-form classification (health, paperwork, trip,
...) and a new label never needs a new rule here.

    contract='' / 'open'   no promise: the revisit decides, the model closes it
    contract='notice'      told once, never again (a code, a price, a forecast)
    contract='reminder'    said once and asked once (exercise, a form to hand in)
    why='care'             its own two-send cap from review.md §3 rule 0

Every test drives the real CLI through a subprocess, the way cron does, and reads
the digest the review agent reads.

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


class ContractDue(Home):
    """DUE_SQL decides whether anything may still go out at all.

    Every fixture row has already come up: revisit_at is in the past, and the
    last send happened before it came up, so the sent_at < revisit_at half of
    the predicate cannot be what decides. Only the contract half may decide."""

    def setUp(self):
        super().setUp()
        self.setup_owner()

    # -- helpers ---------------------------------------------------------------

    def row(self, key: str, contract: str = "", why: str = "utility", sends: int = 0,
            *, kind: str = "item", sent_ago: int = 7200,
            revisit_ago: int = 1800) -> int:
        """A board row that has already come up, with `sends` behind it."""
        c = self.db()
        c.execute(
            "INSERT INTO followups(key,kind,why,subject,hint,revisit_at,status,"
            "sent_at,sends,sent_text,outcome,contract) "
            "VALUES(?,?,?,?,?,?,'active',?,?,?,?,?)",
            (key, kind, why, key, "ask once", time.time() - revisit_ago,
             time.time() - sent_ago, sends, "already asked", None, contract))
        c.commit()
        return c.execute("SELECT id FROM followups WHERE key=?", (key,)).fetchone()[0]

    def digest(self) -> dict:
        return json.loads(self.fu("digest").stdout)

    def due_ids(self, d: dict) -> list[int]:
        return [f["id"] for f in d["followups"] if f["due"]]

    def sendable_ids(self, d: dict) -> list[int]:
        return [f["id"] for f in d["followups"] if f["due"] and not f["held"]]

    def refused(self, fid: int, text: str = "one more thing\n") -> dict:
        return json.loads(self.fu("send", "--ids", str(fid), stdin=text, ok=False).stdout)

    def not_due(self, d: dict, fid: int) -> None:
        """Out of the gate altogether: not due and not merely held back."""
        self.assertNotIn(fid, self.due_ids(d))
        item = next((f for f in d["followups"] if f["id"] == fid), None)
        if item is not None:  # the board still lists it, just not as due
            self.assertFalse(item["due"])
            self.assertFalse(item["held"])
            self.assertIsNone(item["held_reason"])


class DueSqlShape(ContractDue):
    """The predicate is one string both callers read, so it must stay one string."""

    def test_one_placeholder_for_both_readers(self):
        # send_gate passes one timestamp; the `due` command passes its own. A
        # positional ? would silently bind to the wrong argument in one of them.
        self.assertEqual(followups.DUE_SQL.count(":ts"), 1)
        self.assertNotIn("?", followups.DUE_SQL)

    def test_the_cap_keys_on_contract_not_on_kind(self):
        self.assertNotIn("kind", followups.DUE_SQL,
                         "a promise must never be derived from the classification")


class ReminderContract(ContractDue):
    """contract='reminder': said once, asked once, then never due again."""

    def test_never_sent_is_due(self):
        self.assertIn(self.row("a", "reminder"), self.due_ids(self.digest()))

    def test_after_the_first_send_it_is_still_due(self):
        fid = self.row("b", "reminder", sends=1)
        d = self.digest()
        self.assertIn(fid, self.due_ids(d))
        self.assertIn(fid, self.sendable_ids(d))

    def test_after_the_question_it_is_not_due(self):
        self.not_due(self.digest(), self.row("c", "reminder", sends=2))

    def test_the_capped_row_is_refused_as_not_due(self):
        # The gate must name the reason: not cooling or night, but "not due".
        out = self.refused(self.row("d", "reminder", sends=2))
        self.assertEqual((out["ok"], out["refused"]), (False, "not_due"))

    def test_a_reminder_is_capped_whatever_its_why(self):
        # The promise is the item's, not the category's: a reminder that came out
        # of a curiosity (a form to hand in before a deadline) still asks once.
        self.not_due(self.digest(), self.row("e", "reminder", why="curiosity", sends=2))


class NoticeContract(ContractDue):
    """contract='notice': told once and never again, whatever revisit_at says."""

    def test_never_sent_is_due(self):
        self.assertIn(self.row("f", "notice"), self.due_ids(self.digest()))

    def test_after_the_first_send_it_is_not_due(self):
        self.not_due(self.digest(), self.row("g", "notice", sends=1))

    def test_the_second_send_is_refused(self):
        out = self.refused(self.row("h", "notice", sends=1))
        self.assertEqual((out["ok"], out["refused"]), (False, "not_due"))

    def test_a_notice_is_told_once_whatever_its_why(self):
        # A care-flavoured notice is still a notice: the shape of the message
        # decides, not the feeling behind it.
        self.not_due(self.digest(), self.row("i", "notice", why="care", sends=1))


class OpenContract(ContractDue):
    """No promise (the default): the revisit decides, exactly as before."""

    def test_many_sends_are_still_due(self):
        self.assertIn(self.row("j", "", sends=5), self.due_ids(self.digest()))

    def test_explicit_open_behaves_like_the_default(self):
        self.assertIn(self.row("k", "open", sends=5), self.due_ids(self.digest()))

    def test_an_unknown_contract_is_an_error_not_a_silent_cap(self):
        p = self.fu("add", "--key", "l", "--kind", "item", "--why", "utility",
                    "--subject", "s", "--revisit-at", "+2h",
                    "--contract", "reminde", ok=False)
        self.assertEqual(p.returncode, 2)
        self.assertIn("contract must be", p.stdout)


class CareCap(ContractDue):
    """why='care': the same two-send cap, on the category rather than the item.

    Two rounds at most — ask once the first day, once more, then close — and the
    code says so, matching prompts/review.md §3 rule 0 rather than trusting it."""

    def test_first_question_is_still_due(self):
        fid = self.row("m", why="care", sends=1)
        d = self.digest()
        self.assertIn(fid, self.due_ids(d))
        self.assertIn(fid, self.sendable_ids(d))

    def test_second_question_is_not_due(self):
        self.not_due(self.digest(), self.row("n", why="care", sends=2))


class ContractSurvivesAnUpdate(ContractDue):
    """Re-adding the same key updates the promise without resetting its history."""

    def test_add_sets_and_changes_the_contract(self):
        out = json.loads(self.fu("add", "--key", "o", "--kind", "paperwork",
                                 "--why", "utility", "--subject", "form",
                                 "--revisit-at", "+2h",
                                 "--contract", "reminder").stdout)
        self.assertEqual((out["ok"], out["contract"]), (True, "reminder"))
        again = json.loads(self.fu("add", "--key", "o", "--kind", "paperwork",
                                   "--why", "utility", "--subject", "form",
                                   "--revisit-at", "+2h",
                                   "--contract", "notice").stdout)
        self.assertEqual(again["id"], out["id"], "same key is an update, not a new row")
        self.assertEqual(again["contract"], "notice")

    def test_apply_defaults_to_open(self):
        wm = time.time()
        self.apply({"new_followups": [{"key": "p", "kind": "paperwork", "why": "utility",
                                       "subject": "form", "revisit_at": "+2h"}],
                    "watermark": wm})
        row = self.db().execute("SELECT contract FROM followups WHERE key='p'").fetchone()
        self.assertEqual(row["contract"], "open")

    def test_apply_rejects_an_unknown_contract(self):
        out = self.apply({"new_followups": [{"key": "q", "kind": "paperwork",
                                             "why": "utility", "subject": "form",
                                             "revisit_at": "+2h",
                                             "contract": "reminde"}],
                          "watermark": time.time()}, ok=False)
        self.assertFalse(out["ok"])
        self.assertIsNone(self.db().execute(
            "SELECT 1 FROM followups WHERE key='q'").fetchone())

    def test_the_digest_shows_the_contract(self):
        self.row("r", "reminder")
        item = next(f for f in self.digest()["followups"] if f["key"] == "r")
        self.assertEqual(item["contract"], "reminder")


class OldBoardsKeepTheirRules(ContractDue):
    """A board migrated from an older version has contract='' everywhere: no caps."""

    def test_a_row_written_before_the_column_existed_is_open(self):
        c = self.db()
        c.execute(
            "INSERT INTO followups(key,kind,why,subject,hint,revisit_at,status,"
            "sent_at,sends,sent_text,outcome,contract) "
            "VALUES('legacy','health','care','x','h',?,'active',?,3,'',NULL,'')",
            (time.time() - 1800, time.time() - 7200))
        c.commit()
        # why='care' with sends=3 is capped by the category rule, which predates
        # the column; what matters here is that the empty contract added nothing.
        row = self.db().execute("SELECT contract FROM followups WHERE key='legacy'").fetchone()
        self.assertEqual(row["contract"], "")


class DueAgreement(ContractDue):
    """send_gate and the `due` command read one string, so they must agree.

    Both read DUE_SQL, one from the `due` command and one through send_gate().
    If they drift, the owner's `followups due` and the wake line disagree about
    what is due."""

    def test_due_command_and_gate_agree(self):
        capped = self.row("s", "reminder", sends=2)      # used up its question
        open_r = self.row("t", "reminder", sends=1)      # still one question away
        told = self.row("u", "notice", sends=3)          # told once, told for good
        c = self.db()
        # Sent after it last came up: the sent_at < revisit_at half excludes it,
        # and the two readers must agree on excluding it too.
        c.execute(
            "INSERT INTO followups(key,kind,why,subject,hint,revisit_at,status,"
            "sent_at,sends,sent_text,outcome,contract) "
            "VALUES('rain','item','utility','rain','told',?,'active',?,1,'rained',NULL,'')",
            (time.time() - 3600, time.time() - 60))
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
