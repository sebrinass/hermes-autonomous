"""硬门拒绝、冷却挡位可用、push 合成回执与失败不记账。"""
import json

try:
    from helpers import TestEnv
except ImportError:
    from tests.helpers import TestEnv


class TestGatesSend(TestEnv):
    def test_night_silence_cooling_and_30m_slot(self):
        self.update_settings(chat_jitter_minutes=0, chat_min_gap_minutes=0)
        fid1 = self.add_via_apply(why="utility", contract="notice", subject="提醒A", revisit_at="now")
        fid2 = self.add_via_apply(why="care", contract="echo", subject="提醒B", revisit_at="now")

        # 夜间拒绝
        self.set_now("2026-12-24T23:30:00+08:00")
        p_night = self.run_cli("send", "--ids", fid1, "--text", "夜里消息")
        self.assertEqual(p_night.returncode, 1)
        self.assertEqual(json.loads(p_night.stdout)["refused"], "night")
        self.assertEqual(self.fake_calls(), [])

        # 静默拒绝与解除
        self.set_now(self.t0)
        self.run_json("silence", "--for", "2h", "--reason", "主人想安静")
        dn = self.run_json("digest")
        self.assertFalse(dn["may_send"])
        self.assertEqual(dn["hold_all_reason"], "silenced")
        p_sil = self.run_cli("send", "--ids", fid1, "--text", "静默期消息")
        self.assertEqual(json.loads(p_sil.stdout)["refused"], "silenced")
        self.run_json("silence", "--owner-resume")
        self.assertFalse(self.inproc_digest()["hold_all_reason"])

        # 真发出后冷却 25 分钟：10 分钟拒，30 分钟可发
        s1 = self.inproc_send(fid1, "第一条")
        self.assertTrue(s1["ok"])
        self.set_now(self.t0 + 10 * 60)
        p_cd = self.run_cli("send", "--ids", fid2, "--text", "冷却中第二条")
        self.assertEqual(json.loads(p_cd.stdout)["refused"], "cooling")
        dc = self.inproc_digest()
        fitem = next(x for x in dc["followups"] if x["id"] == fid2)
        self.assertTrue(fitem["held"])
        self.assertEqual(fitem["held_reason"], "cooling")

        self.set_now(self.t0 + 31 * 60)
        s2 = self.inproc_send(fid2, "30分钟后再关心一句", next_arg="30m")
        self.assertTrue(s2["ok"], s2)
        self.assertEqual(len(self.bot_deliver_calls()), 2)

    def test_share_daily_cap(self):
        self.update_settings(share_daily_max=1, chat_jitter_minutes=0, chat_min_gap_minutes=0)
        s1_id = self.add_via_apply(why="share", contract="notice", subject="分享1", revisit_at="now")
        s2_id = self.add_via_apply(why="share", contract="notice", subject="分享2", revisit_at="now")
        self.assertTrue(self.inproc_send(s1_id, "第一个分享")["ok"])
        self.set_now(self.t0 + 30 * 60)
        d = self.inproc_digest()
        it2 = next(x for x in d["followups"] if x["id"] == s2_id)
        self.assertEqual(it2["held_reason"], "share_daily_cap")
        p2 = self.run_cli("send", "--ids", s2_id, "--text", "第二个分享")
        self.assertEqual(json.loads(p2.stdout)["refused"], "share_daily_cap")
        self.assertEqual(len(self.bot_deliver_calls()), 1)

    def test_push_synthetic_receipt_and_nonpush_no_mid_fails(self):
        self.update_settings(deliver_via="push")
        self.set_send_mode("no_mid")
        fid = self.add_via_apply(why="utility", contract="notice", subject="推送无回执测试", revisit_at="now")
        res = self.run_json("send", "--ids", fid, "--text", "测试 push 无回执")
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["message_id"].startswith("push-"))

        # 非 push 渠道没有 message_id 视为失败，不记账并写 send_errors
        self.set_now(self.t0 + 3600)
        self.run_json("setup", "--dm-target", "weixin:owner123")
        fid2 = self.add_via_apply(why="utility", contract="notice", subject="微信渠道无回执", revisit_at="now")
        p = self.run_cli("send", "--ids", fid2, "--text", "不应记账")
        self.assertEqual(p.returncode, 1)
        self.assertFalse(json.loads(p.stdout)["ok"])
        conn = self.followups_conn()
        r = conn.execute("SELECT sends, sent_text FROM followups WHERE id=?", (fid2,)).fetchone()
        self.assertEqual(r["sends"], 0)
        errs = conn.execute("SELECT COUNT(*) FROM events WHERE kind='send'").fetchone()[0]
        self.assertEqual(errs, 1)
        send_errs = conn.execute("SELECT COUNT(*) FROM send_errors").fetchone()[0]
        self.assertEqual(send_errs, 1)
        conn.close()

    def test_send_failure_records_error_not_send(self):
        self.update_settings(deliver_via="push")
        self.set_send_mode("fail")
        fid = self.add_via_apply(why="care", contract="echo", subject="失败测试", revisit_at="now")
        p = self.run_cli("send", "--ids", fid, "--text", "会失败的消息")
        self.assertEqual(p.returncode, 1)
        self.assertFalse(json.loads(p.stdout)["ok"])
        conn = self.followups_conn()
        r = conn.execute("SELECT status, sends, sent_at FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual((r["status"], r["sends"]), ("active", 0))
        self.assertIsNone(r["sent_at"])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM kv WHERE key='last_send'").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM send_errors").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE kind='send'").fetchone()[0], 0)
        conn.close()
