"""TESTBED.md must stay runnable: it is the runbook a container configurator follows.

The prose is written for someone who will not read the code, so every command in it
has to keep being true: a renamed subcommand, a flag that stopped existing or a
section that gets deleted on a rewrite would break the run, not just the test.
These checks are deliberately flat — they pin the section headings, the exact
command spellings and the safety warning, nothing else.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTBED_NAME = "TESTBED.md"
READMES = ("README.md", "README.zh-CN.md")

# One heading per section, in the order the runbook walks the container through.
# Numbered so a reader can tell they are mid-way instead of having missed something.
SECTIONS = (
    "## 1. 容器要求",
    "## 2. 安装",
    "## 3. 配置",
    "## 4. cron",
    "## 5. 纯机制测试",
    "## 6. 冒烟清单",
    "## 7. 真跑 5 天验收记录模板",
    "## 8. 排查",
    "## 9. 与其他文档的关系",
)

# Each one is a command the reader copies out of the doc, not prose about one.
COMMANDS = (
    "hermes plugins install https://github.com/sebrinass/hermes-autonomous",
    "hermes plugins enable hermes-autonomous",
    "hermes plugins doctor hermes-autonomous",
    'followups.py setup \\',
    'cp "$PLUGIN/cron/"*.py "$HERMES_HOME/scripts/"',
    "python3 scripts/simulate.py",
)

# The reminder hook-up section: both job shapes end in one `remind` call, and the
# `--told` flag is where a promise gets spent — so all four words have to be in it.
REMINDER_NEEDLES = ("提醒类任务怎么接回音", "remind", "--told", "notice", "reminder")

# What the four disclosure strings are about (asserted in test_followups /
# test_contract_docs); kept here so a rewrite of the docs cannot drop them either.
DISCLOSURE = ("hermes send", "hermes -z", "followups.py apply", "scripts/decide.py")


class TestbedSections(unittest.TestCase):
    def setUp(self):
        self.path = ROOT / TESTBED_NAME
        self.text = self.path.read_text(encoding="utf-8") if self.path.exists() else ""

    def test_the_runbook_exists(self):
        self.assertTrue(self.path.exists(), f"{TESTBED_NAME} is missing from the repo root")

    def test_all_sections_are_there_in_order(self):
        # Order matters: it is the order the container gets built up in.
        pos = -1
        for heading in SECTIONS:
            with self.subTest(heading=heading):
                found = self.text.find(heading)
                self.assertNotEqual(found, -1, f"{TESTBED_NAME}: no {heading}")
                self.assertGreater(found, pos, f"{heading} out of order")
                pos = found


class TestbedCommands(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / TESTBED_NAME).read_text(encoding="utf-8")

    def test_install_enable_doctor_are_all_there(self):
        for cmd in COMMANDS:
            self.assertIn(cmd, self.text, f"{TESTBED_NAME}: {cmd!r}")

    def test_setup_explains_the_three_switches(self):
        # The three opt-in switches are the whole point of a first container run.
        for flag, word in (("--dev-log", "dev_log"), ("--shadow", "shadow"),
                           ("--no-silence-tool", "no-silence-tool")):
            self.assertIn(flag, self.text, f"{TESTBED_NAME}: {flag}")
            self.assertIn(word, self.text)

    def test_the_fake_clock_is_documented_both_ways(self):
        # --now for one call, the env var for a shell that stays on a fake day.
        self.assertIn("--now", self.text)
        self.assertIn("AUTONOMY_FAKE_NOW", self.text)

    def test_the_four_replay_scenarios_are_named(self):
        # The reader runs one line per scenario; a typo in a filename kills the step.
        sim = ROOT / "scenarios" / "sim"
        for name in ("quiet-week.json", "busy-day.json", "night-and-morning.json",
                    "multi-channel.json"):
            self.assertIn(name, self.text, f"{TESTBED_NAME}: {name}")
            self.assertTrue((sim / name).exists(), f"missing scenario {name}")


class TestbedReminderHook(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / TESTBED_NAME).read_text(encoding="utf-8")

    def test_the_reminder_section_is_there(self):
        for needle in REMINDER_NEEDLES:
            self.assertIn(needle, self.text, f"{TESTBED_NAME}: {needle!r}")

    def test_the_key_advice_is_a_dated_key(self):
        # Reusing a key updates the same item, so the advice has to say "date in it".
        self.assertIn("--key", self.text)
        self.assertRegex(self.text, r"key.*日期|日期.*key")

    def test_both_job_shapes_are_shown(self):
        self.assertIn("no_agent", self.text)
        self.assertIn("echo", self.text)


class TestbedSafety(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / TESTBED_NAME).read_text(encoding="utf-8")

    def test_the_home_is_named_and_the_warning_is_kept(self):
        self.assertIn("HERMES_HOME", self.text)
        # The one mistake that reaches the real install: mounting its home.
        self.assertIn("不要挂载真机", self.text,
                       "TESTBED.md must keep telling the reader not to mount the real home")
        self.assertIn("~/.hermes", self.text)


class TestbedSmokeChecklist(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / TESTBED_NAME).read_text(encoding="utf-8")

    def test_the_checklist_is_clickable(self):
        # A markdown checklist, not a prose list: the reader ticks it off by hand.
        boxes = re.findall(r"^- \[ \]", self.text, flags=re.MULTILINE)
        self.assertGreaterEqual(len(boxes), 8,
                                "the smoke checklist should have one box per item")

    def test_each_item_is_a_distinct_check(self):
        items = re.findall(r"^- \[ \] (.+)$", self.text, flags=re.MULTILINE)
        self.assertGreaterEqual(len(items), 8)
        # No accidental duplicates: a duplicated box means a duplicated test.
        self.assertEqual(len(items), len(set(items)), "duplicate checklist item")


class TestbedLinkedFromBothReadmes(unittest.TestCase):
    def test_both_readmes_point_at_the_runbook(self):
        for name in READMES:
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("](TESTBED.md)", text, f"{name}: no link to {TESTBED_NAME}")
            self.assertIn("TESTBED.md", text)


class DisclosureStringsStillPresent(unittest.TestCase):
    """Asserted again here on purpose: the runbook is a third place the prose can
    be rewritten, and these four are the disclosure contract the READMEs owe."""

    def test_the_four_strings_survive_in_both_readmes(self):
        for name in READMES:
            text = (ROOT / name).read_text(encoding="utf-8")
            for needle in DISCLOSURE:
                self.assertIn(needle, text, f"{name}: {needle!r}")


if __name__ == "__main__":
    unittest.main()
