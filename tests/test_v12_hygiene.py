"""v1.2 静态红线：prompt 行数/关键字/占位符、脚本行数、plugin 版本与文档同步。"""
import re
from pathlib import Path

try:
    from helpers import ROOT, SCRIPTS, TestEnv
except ImportError:
    from tests.helpers import ROOT, SCRIPTS, TestEnv


class TestV12Hygiene(TestEnv):
    def test_review_prompt_v12_limits_keywords_and_no_mood_fill(self):
        text = (ROOT / "prompts" / "review.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(text.splitlines()), 200)
        self.assertLessEqual(text.count("shell"), 2)
        self.assertLessEqual(len(re.findall(r"shell", text, flags=re.I)), 2)
        for line in text.splitlines():
            if "shell" in line.lower():
                self.assertIn("严禁", line)
                self.assertIn("不存在", line)
        self.assertIn("{{ASSISTANT_NAME}}", text)
        self.assertIn("{{OWNER_NAME}}", text)
        for kw in ("digest.chat_budget", "ping", "digest.ping.go", "outing.focus", "outing.weekly",
                   "share_kind", "origin", "tone_hint", "already_covered", "main_silent", "botchat:", "回声", "terminal"):
            self.assertIn(kw, text, kw)
        self.assertNotIn("share_daily_max", text)
        self.assertNotIn('"mood":', text)
        self.assertNotIn("happy", text)
        self.assertNotIn('"code":', text)

    def test_plugin_version_scripts_limits_and_docs_sync(self):
        plug = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
        self.assertIn('version: "1.3.0"', plug)
        self.assertNotIn("update_url", plug)
        scripts = sorted((ROOT / "scripts").glob("*.py"))
        self.assertTrue(any(p.name == "cadence.py" for p in scripts))
        self.assertTrue(any(p.name == "pushlane.py" for p in scripts))
        for p in scripts:
            n = len(p.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(n, 320, f"{p.name} has {n} lines")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        install = (ROOT / "docs" / "INSTALL.md").read_text(encoding="utf-8")
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        keys = ("daily_chat_max", "chat_min_gap_minutes", "chat_jitter_minutes", "chat_ping",
                "chat_ping_idle_hours", "interests", "outing_pool_max", "share_weekly_caps",
                "notes_fact_days", "notes_pref_days")
        for k in keys:
            self.assertIn(k, readme, f"README missing {k}")
            self.assertIn(k, install, f"INSTALL missing {k}")
        for kw in ("send --ping", "interests", "origin", "share_kind", "mood", "notes del"):
            self.assertIn(kw, readme)
        self.assertIn("## [1.3.0]", changelog)
        self.assertIn("## [1.2.0]", changelog)
        self.assertIn("1.3.0", install)
        self.assertIn("send --ping", install)
        self.assertIn("interests", install)
        self.assertIn("notes del", install)

    def test_expected_prompt_shell_line_only_prohibition(self):
        text = (ROOT / "prompts" / "review.md").read_text(encoding="utf-8")
        hits = [ln for ln in text.splitlines() if "shell" in ln.lower()]
        self.assertEqual(len(hits), 1)
        self.assertIn("不存在 shell 工具，严禁调用 shell", hits[0])
