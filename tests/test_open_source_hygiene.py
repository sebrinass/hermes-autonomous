"""Open-source hygiene guard: block private identifiers, hosts, chat snippets, and secrets."""
import os
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".venv", "venv"}


def _banned_rules():
    # Every entry is concatenated from fragments so this file never contains a full literal.
    case_insensitive = [
        "bu" + "bu",
        "xiao" + "bu",
        "li" + "wen",
        "o9" + "cq80",
        "00" + "CB5D",
    ]
    case_sensitive = [
        "小" + "李",
        "小" + "布",
        "布" + "布",
        "192." + "168.",
        "f7b" + "798b76064",
        "@im." + "wechat",
        "原" + "色",
        "追" + "觅",
        "崩" + "铁",
        "魅" + "族",
        "攀枝" + "花",
        "高碑" + "店",
        "耀嘉" + "音",
        "我来" + "关哈",
        "C:" + "\\Users\\",
    ]
    patterns = [
        re.compile("sk-" + r"[A-Za-z0-9]{20,}"),
        re.compile("gh" + r"p_[A-Za-z0-9]{20,}"),
    ]
    return case_insensitive, case_sensitive, patterns


class TestOpenSourceHygiene(unittest.TestCase):
    def test_no_private_identifiers_or_secrets_anywhere(self):
        ci, cs, patterns = _banned_rules()
        hits = []
        for dirpath, dirnames, filenames in os.walk(ROOT):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for name in sorted(filenames):
                path = Path(dirpath) / name
                if path.suffix.lower() in (".pyc", ".pyo"):
                    continue
                raw = path.read_bytes()
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                low = text.lower()
                rel = path.relative_to(ROOT).as_posix()
                for word in ci:
                    if word.lower() in low:
                        hits.append(f"{rel}: banned ci fragment index {ci.index(word)}")
                for word in cs:
                    if word in text:
                        hits.append(f"{rel}: banned fragment index {cs.index(word)}")
                for i, rx in enumerate(patterns):
                    if rx.search(text):
                        hits.append(f"{rel}: secret pattern #{i}")
        self.assertEqual(hits, [], "\n".join(hits[:30]))

    def test_prompt_plugin_and_script_limits(self):
        review = (ROOT / "prompts" / "review.md").read_text(encoding="utf-8")
        self.assertIn("{{ASSISTANT_NAME}}", review)
        self.assertIn("{{OWNER_NAME}}", review)
        self.assertLessEqual(review.count("shell"), 2)
        self.assertLessEqual(len(re.findall("sh" + "ell", review, flags=re.I)), 2)
        for line in review.splitlines():
            if "shell" in line:
                self.assertTrue("严禁" in line and "不存在" in line, line)

        plug = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
        self.assertNotIn("update" + "_url", plug)
        for script in (ROOT / "scripts").glob("*.py"):
            n = len(script.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(n, 320, f"{script.name} has {n} lines")


if __name__ == "__main__":
    unittest.main()
