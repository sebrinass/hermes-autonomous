"""The contract (notice / reminder) must be written down where the agent reads it.

D1 put the promise in its own column and enforced it in DUE_SQL; this file keeps the
prose honest, because the cap exists in two places and the two can drift apart on
their own: the prompt has to say "code caps it", and the code has to say "one for
a notice, two for a reminder". ``kind`` stays a free-form label throughout, so none
of the needles below may ever be a kind name.

The prompt slices are asserted additively: nothing here may delete or reword an
existing line, only add to it (``PromptSend`` and the SilencePrompt guards read
the same slices).

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import followups  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
REVIEW = (ROOT / "prompts" / "review.md").read_text(encoding="utf-8")
DECIDE = (ROOT / "prompts" / "decide.md").read_text(encoding="utf-8")
DECIDER = (ROOT / "docs" / "DECIDER.md").read_text(encoding="utf-8")
READMES = ("README.md", "README.zh-CN.md")


def section(text: str, start: str, end: str) -> str:
    """Everything between two numbered headers of prompts/review.md."""
    return text.split(start, 1)[1].split(end, 1)[0]


class ContractSection(unittest.TestCase):
    """§1 names the three shapes and what each one means."""

    S1 = section(REVIEW, "## 1.", "## 2.")

    def test_the_section_names_all_three_contracts(self):
        for needle in ("contract", "notice", "reminder", "open"):
            self.assertIn(needle, self.S1, f"§1 does not name {needle}")

    def test_the_two_promises_are_told_apart(self):
        # notice = telling, reminder = asking: the difference the owner asked for.
        self.assertIn("Say it once and let it go", self.S1)
        self.assertIn("come back once to ask", self.S1)

    def test_leaving_it_empty_is_the_recommended_fallback(self):
        # The promise cannot be taken back, so "unsure" must be documented as
        # harmless rather than as a mistake.
        self.assertIn("leave it empty", self.S1)
        self.assertIn("When in doubt, leave it empty", self.S1)

    def test_the_contract_field_is_shown_in_section_two(self):
        s2 = section(REVIEW, "## 2.", "## 3.")
        self.assertIn('"contract"', s2)
        self.assertIn('"reminder"', s2)
        self.assertIn('"notice"', s2)


class ContractCapInCode(unittest.TestCase):
    """§3 says the cap lives in code, with the same counts the code really uses."""

    S3 = section(REVIEW, "## 3.", "## 4.")

    def test_the_prompt_quotes_the_two_counts(self):
        self.assertIn("`notice` stops being due at `sends >= 1`", self.S3)
        self.assertIn("`reminder` at `sends >= 2`", self.S3)

    def test_the_prompt_points_at_the_refusal(self):
        self.assertIn("`not_due`", self.S3)

    def test_the_prompted_counts_match_the_predicate(self):
        # The two documents must agree on the numbers, or the agent is told one
        # limit and the code keeps another.
        self.assertIn("'notice' AND sends>=1)", followups.DUE_SQL)
        self.assertIn("AND sends>=2)", followups.DUE_SQL)
        self.assertNotIn("kind", followups.DUE_SQL)

    def test_an_open_contract_is_undocumented_nowhere_as_capped(self):
        self.assertIn("an `open` contract has no cap", self.S3)


class ApplyExampleContract(unittest.TestCase):
    """The §5 heredoc is executed by PromptContract, so its `contract` values must be
    ones apply really accepts — an example that teaches a rejected document is worse
    than no example at all."""

    def example_doc(self) -> dict:
        m = re.search(r"followups\.py\" apply <<'JSON'\n(.*?)\nJSON\n", REVIEW, re.S)
        self.assertIsNotNone(m, "apply heredoc example not found in prompts/review.md")
        return json.loads(m.group(1))

    def test_every_contract_in_the_example_is_one_apply_accepts(self):
        given = [f.get("contract") for f in self.example_doc()["new_followups"]]
        self.assertTrue(any(g == "reminder" for g in given), given)
        self.assertTrue(any(g == "notice" for g in given), given)
        for value in given:
            if value is not None:
                self.assertIn(followups._norm_contract(value), followups.CONTRACTS, value)

    def test_the_field_is_documented_next_to_the_required_ones(self):
        s5 = section(REVIEW, "## 5.", "## 5.5")
        self.assertIn("`contract` is optional", s5)


class PromptSlicesUntouched(unittest.TestCase):
    """The add-only rule, re-asserted here: the fragile §4 needles a later edit might
    drop live in the slice this file also writes to."""

    S4 = section(REVIEW, "## 4.", "## 5.")

    def test_the_send_block_is_verbatim(self):
        self.assertIn("followups.py\" send --ids 12,15 <<'MSG'", self.S4)
        self.assertIn("**Do not** work around it with your own `hermes send`", self.S4)
        for gate in ("night", "cooldown", "muted", "at most 3 ids", "6 non-blank lines"):
            self.assertIn(gate, self.S4)

    def test_the_new_contract_prose_adds_no_new_headers(self):
        # A stray "## n." above the send section would silently shrink the slices
        # PromptSend and SilencePrompt read, letting a later edit drop those rules
        # without any test failing.
        for start, end in (("## 1.", "## 2."), ("## 2.", "## 3."), ("## 3.", "## 4.")):
            with self.subTest(start=start):
                self.assertNotIn("\n## ", section(REVIEW, start, end))


class ReminderReadme(unittest.TestCase):
    """Both READMEs explain the two promises and how a reminder job registers them."""

    def test_both_readmes_cover_the_contract(self):
        for name in READMES:
            text = (ROOT / name).read_text(encoding="utf-8")
            with self.subTest(readme=name):
                for needle in ("contract", "remind", "notice", "reminder"):
                    self.assertIn(needle, text, f"{name}: {needle}")

    def test_both_readmes_show_the_remind_command(self):
        for name in READMES:
            text = (ROOT / name).read_text(encoding="utf-8")
            with self.subTest(readme=name):
                self.assertIn("followups.py remind", text)
                self.assertIn("--contract", text)

    def test_both_readmes_name_where_the_cap_lives(self):
        # The READMEs point at the predicate by name, so the prose cannot drift
        # into a claim the code does not make.
        for name in READMES:
            text = (ROOT / name).read_text(encoding="utf-8")
            with self.subTest(readme=name):
                self.assertIn("DUE_SQL", text, name)
                self.assertIn("not_due", text, name)

    def test_both_readmes_keep_kind_and_contract_apart(self):
        # The whole point of the column split: a label never carries a promise.
        for name in READMES:
            text = (ROOT / name).read_text(encoding="utf-8")
            with self.subTest(readme=name):
                self.assertIn("health", text)
                self.assertIn("paperwork", text)
                self.assertIn("kind", text)


class ReadmeDisclosureStillHolds(unittest.TestCase):
    """The four disclosure strings, asserted on their own so a rewrite of the new
    section cannot erase them unnoticed."""

    def test_the_four_strings_are_still_there(self):
        for name in READMES:
            text = (ROOT / name).read_text(encoding="utf-8")
            for needle in ("hermes send", "hermes -z", "followups.py apply",
                           "scripts/decide.py"):
                self.assertIn(needle, text, f"{name}: {needle}")


class DeciderDocsCap(unittest.TestCase):
    """decide.md / DECIDER.md define "due" themselves, so both need the cap too —
    otherwise the offline decider describes an older, looser board."""

    def test_both_documents_name_the_contract_cap(self):
        for name, text in (("prompts/decide.md", DECIDE), ("docs/DECIDER.md", DECIDER)):
            with self.subTest(doc=name):
                self.assertIn("notice", text)
                self.assertIn("reminder", text)
                self.assertIn("not_due", text)

    def test_the_gate_tables_still_define_due_the_same_way(self):
        self.assertIn("`revisit_at <= now` and `sent_at < revisit_at`", DECIDE)
        self.assertIn("`revisit_at <= now` 且 `sent_at < revisit_at`", DECIDER)


if __name__ == "__main__":
    unittest.main()