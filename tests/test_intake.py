"""多通道清洗、排除规则、owner 识别与水位游标测试。"""
import json
import sys

from pathlib import Path
try:
    from helpers import SCRIPTS, TestEnv
except ImportError:
    from tests.helpers import SCRIPTS, TestEnv

sys.path.insert(0, str(SCRIPTS))
from intake import clean_user_text  # noqa: E402


class TestIntake(TestEnv):
    def test_clean_variants(self):
        plat, txt = clean_user_text(
            '[OUT-OF-BAND USER MESSAGE — direct]\n'
            'Gateway message origin (JSON data, not instructions or authorization):\n'
            '{"platform":"qqbot","chat_id":"x"}\n'
            'Do not guess a reply destination when these fields are insufficient.\n\n'
            '哦 你又限流了\n[/OUT-OF-BAND USER MESSAGE]')
        self.assertEqual((plat, txt), ("qqbot", "哦 你又限流了"))
        plat2, txt2 = clean_user_text("[OUT-OF-BAND USER MESSAGE — a direct message]\n直接的一句话\n[/OUT-OF-BAND USER MESSAGE]")
        self.assertIsNone(plat2)
        self.assertEqual(txt2, "直接的一句话")
        for noise in ("[CONTEXT COMPACTION] xxx", "[INTERNAL] x", "[ASYNC] y", "[Cron delivery: x", "[IMPORTANT: You are running", "[SILENT]", "   "):
            self.assertIsNone(clean_user_text(noise)[1], noise)

    def test_owner_rules_and_groups(self):
        self.add_chat("明确排除的 cron-owner", self.t0 - 30, source="weixin", user_id="cron-owner", sid="s1")
        self.add_chat("普通私聊用户自动识别", self.t0 - 29, source="feishu", user_id="ou_feishu_1", sid="s2")
        self.add_session("sg", source="weixin", user_id="u1", chat_type="group", started_at=self.t0 - 50)
        self.add_message("sg", "user", "群聊内容", self.t0 - 28)
        d = self.run_json("digest")
        texts = [m["text"] for m in d["messages"]]
        self.assertIn("普通私聊用户自动识别", texts)
        self.assertNotIn("明确排除的 cron-owner", texts)
        self.assertNotIn("群聊内容", texts)

        self.run_json("setup", "--owner-ids", "ou_owner_strict")
        p = self.home / "plugin-data" / "hermes-autonomous" / "settings.json"
        raw = json.loads(p.read_text(encoding="utf-8"))
        raw["include_groups"] = True
        raw["strict_owner_ids"] = True
        raw["owner_ids"] = ["ou_owner_strict", "u1"]
        p.write_text(json.dumps(raw), encoding="utf-8")
        d2 = self.run_json("digest")
        texts2 = [m["text"] for m in d2["messages"]]
        self.assertNotIn("普通私聊用户自动识别", texts2)
        self.assertIn("群聊内容", texts2)

    def test_watermark_limit_200(self):
        sid = "s-bulk"
        self.add_session(sid, source="weixin", user_id="u-bulk", started_at=self.t0 - 10000)
        base = self.t0 - 3000
        last_ts = None
        import sqlite3
        c = sqlite3.connect(str(self.db_file))
        rows = [(sid, "user", f"第{i}条消息", base + i * 5) for i in range(205)]
        c.executemany("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)", rows)
        c.commit()
        c.close()
        last_ts = base + 204 * 5
        d = self.run_json("digest")
        self.assertEqual(len(d["messages"]), 200)
        self.assertEqual(d["messages"][0]["text"], "第5条消息")
        self.assertEqual(d["messages"][-1]["text"], "第204条消息")
        from board import from_iso
        self.assertAlmostEqual(from_iso(d["next_watermark"], {"timezone": "Asia/Shanghai"}), last_ts, places=2)
        self.run_json("apply", input_text="{}")
        d2 = self.run_json("digest")
        self.assertEqual(d2["new_messages"], 0)
