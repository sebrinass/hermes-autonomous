"""时间解析容错、部分坏数据不拖死整批、未处理到期条目自动顺延 4h。"""
import sys

try:
    from helpers import SCRIPTS, TestEnv
except ImportError:
    from tests.helpers import SCRIPTS, TestEnv

sys.path.insert(0, str(SCRIPTS))
from board import parse_time_spec  # noqa: E402


class TestResilience(TestEnv):
    def test_parse_time_spec_matrix(self):
        now, settings = self.t0, {"timezone": "Asia/Shanghai"}
        self.assertIsNone(parse_time_spec("no", now, 14400, settings))
        self.assertEqual(parse_time_spec("now", now, 14400, settings), now)
        self.assertEqual(parse_time_spec("0m", now, 14400, settings), now)
        for s, sec in (("30m", 1800), ("1h", 3600), ("2h", 7200), ("4h", 14400), ("8h", 28800), ("1d", 86400), ("+90m", 5400), ("+12h", 43200), ("+2d", 172800)):
            self.assertAlmostEqual(parse_time_spec(s, now, 14400, settings), now + sec, places=3, msg=s)
        self.assertAlmostEqual(parse_time_spec(1200, now, 14400, settings), now + 1200, places=3)
        self.assertEqual(parse_time_spec(now + 7200, now, 14400, settings), now + 7200)
        ts_iso = parse_time_spec("2026-12-25T10:00:00+08:00", now, 14400, settings)
        ts_naive = parse_time_spec("2026-12-25 10:00", now, 14400, settings)
        self.assertEqual(ts_iso, ts_naive)
        self.assertGreater(ts_iso, now)
        self.assertEqual(parse_time_spec("半小时", now, 14400, settings), now + 1800)
        self.assertEqual(parse_time_spec("一小时", now, 14400, settings), now + 3600)
        self.assertEqual(parse_time_spec("完全不认识", now, 14400, settings), now + 14400)
        self.assertEqual(parse_time_spec("2020-01-01 00:00", now, 28800, settings), now + 28800)

    def test_partial_bad_batch_commits_good_rows(self):
        good0 = self.add_via_apply(why="care", contract="echo", subject="原有条目", revisit_at="4h")
        res = self.run_json("apply", input_text="""{
          "add": [
            {"why":"care","contract":"echo","subject":"合法新条目","next":"1h"},
            {"contract":"echo"},
            "not-a-dict",
            {"why":"share","subject":"分享会被强制notice","next":"乱写的next"}
          ],
          "decisions": [
            {"id": 424242, "action": "close"},
            {"id": %d, "action": "silent", "next": "next 乱写 ~~~"},
            {"id": %d, "action": "bogus_action"},
            12345
          ],
          "notes": "should-be-list",
          "mood": "also-bad"
        }""" % (good0, good0))
        self.assertTrue(res["ok"])
        self.assertTrue(len(res["skipped"]) >= 6)
        self.assertEqual(len(res["applied"]["added"]), 2)
        conn = self.followups_conn()
        share_row = conn.execute("SELECT contract, status FROM followups WHERE subject LIKE '分享%'").fetchone()
        self.assertEqual(share_row["contract"], "notice")
        # good0 的 revisit_at 被有效更新而非回滚
        self.assertEqual(len(res["applied"]["updated"]), 1)
        conn.close()

    def test_auto_snooze_only_unmentioned_unchanged_active(self):
        self.update_settings(chat_jitter_minutes=0)
        a = self.add_via_apply(why="care", contract="echo", subject="A", revisit_at="now", next="now")
        b = self.add_via_apply(why="care", contract="echo", subject="B", revisit_at="now", next="now")
        c = self.add_via_apply(why="curiosity", contract="notice", subject="C", revisit_at="now")
        self.run_json("digest")
        # c 在 digest 后被外部改了时间，A 被 decisions 提到，B 完全没被提
        conn = self.followups_conn()
        conn.execute("UPDATE followups SET revisit_at=? WHERE id=?", (self.t0 + 7200, c))
        conn.commit()
        res = self.run_json("apply", input_text='{"decisions":[{"id":%d,"action":"silent","next":"1h"}]}' % a)
        snoozed = res["applied"]["auto_snoozed"]
        self.assertIn(b, snoozed)
        self.assertNotIn(a, snoozed)
        self.assertNotIn(c, snoozed)
        rb = conn.execute("SELECT revisit_at FROM followups WHERE id=?", (b,)).fetchone()
        self.assertAlmostEqual(rb["revisit_at"], self.t0 + 4 * 3600, delta=3)
        self.assertGreater(conn.execute("SELECT COUNT(*) FROM events WHERE kind='auto_snooze'").fetchone()[0], 0)
        # 不再调 digest 直接再次空 apply 不会重复顺延
        res2 = self.run_json("apply", input_text="{}")
        self.assertEqual(res2["applied"]["auto_snoozed"], [])
        conn.close()
