"""v1.2 慢心情：真实互动驱动三档、12h 最短停留、24h 窗口衰减、自动计算不填 mood。"""
import json
import sys

try:
    from helpers import SCRIPTS, TestEnv
except ImportError:
    from tests.helpers import SCRIPTS, TestEnv

sys.path.insert(0, str(SCRIPTS))
import board  # noqa: E402
import mood  # noqa: E402


class TestMood(TestEnv):
    def _state(self, conn):
        raw = board.kv_get(conn, "mood_state")
        return json.loads(raw) if raw else None

    def test_off_returns_none_ignores_field_and_no_side_effects(self):
        self.update_settings(mood=False)
        fid = self.add_via_apply(why="utility", contract="notice", subject="交表提醒", revisit_at="now")
        res = self.inproc_apply({"decisions": [{"id": fid, "action": "close", "outcome": "annoyed"}],
                                 "mood": "not-a-list"})
        self.assertTrue(res["ok"])
        self.assertFalse(any(x.get("where") == "mood" for x in res["skipped"]), res["skipped"])
        conn = self.followups_conn()
        self.assertIsNone(self._state(conn))
        self.assertIsNone(mood.evaluate(conn, board.load_settings(), self.t0))
        self.assertIsNone(mood.stored_view(conn, board.load_settings()))
        conn.close()
        self.assertIsNone(self.inproc_digest()["mood"])

    def test_normal_initial_good_from_reply_and_dwell(self):
        self.update_settings(mood=True)
        d0 = self.inproc_digest()
        self.assertEqual(d0["mood"]["state"], "normal")
        self.assertEqual(d0["mood"]["band"], "normal")
        self.assertIn("平常", d0["mood"]["tone_hint"])
        conn = self.followups_conn()
        self.assertEqual(self._state(conn), {"state": "normal", "since": self.t0})
        conn.close()

        # 主动 send 后 4 小时内主人真实回复 -> desired=good，但 12h 最短停留内不变
        t_send = self.t0 + 3600
        conn = self.followups_conn()
        board.log_event(conn, "send", {"ids": [1], "whys": ["care"], "text": "问了句", "charged": True}, t_send)
        conn.commit()
        conn.close()
        self.add_chat("刚看到，已经弄好啦", t_send + 600, source="weixin", user_id="wx-mood", sid="s-mood")
        d_early = self.inproc_digest(now=t_send + 700)
        self.assertEqual(d_early["mood"]["state"], "normal")

        t_late = self.t0 + 13 * 3600
        d_late = self.inproc_digest(now=t_late)
        self.assertEqual(d_late["mood"]["state"], "good")
        self.assertEqual(d_late["mood"]["band"], "high")
        self.assertIn("心情不错", d_late["mood"]["tone_hint"])

        # 没有真实回复（reply 不在 4h 内）不算 good；无信号回 normal（12h 已过）
        self.update_settings(mood=True, chat_ping=False)
        conn = self.followups_conn()
        board.log_event(conn, "send", {"ids": [2], "text": "又问了句", "charged": True}, t_late + 60)
        conn.commit()
        conn.close()
        self.add_chat("很久之后的回复不算", t_late + 60 + 5 * 3600, source="weixin", user_id="wx-mood", sid="s-mood")
        d_decay = self.inproc_digest(now=t_late + 13 * 3600)
        self.assertEqual(d_decay["mood"]["state"], "normal")

    def test_low_from_annoyed_or_three_send_errors(self):
        self.update_settings(mood=True)
        self.inproc_digest()
        t = self.t0 + 13 * 3600
        conn = self.followups_conn()
        board.log_event(conn, "close", {"id": 9, "outcome": "annoyed"}, t - 100)
        conn.commit()
        conn.close()
        d = self.inproc_digest(now=t)
        self.assertEqual(d["mood"]["state"], "low")
        self.assertEqual(d["mood"]["band"], "low")
        self.assertIn("有点蔫", d["mood"]["tone_hint"])

        # 另一个库：近 24h 三次 send_errors -> low；两次不 low
        self.tearDown()
        self.setUp()
        self.update_settings(mood=True)
        self.inproc_digest()
        t2 = self.t0 + 13 * 3600
        conn = self.followups_conn()
        for k in range(2):
            conn.execute("INSERT INTO send_errors (ts, ids, error) VALUES (?,?,?)", (t2 - 200 - k, "1", "err"))
        conn.commit()
        conn.close()
        self.assertEqual(self.inproc_digest(now=t2)["mood"]["state"], "normal")
        d2_low = self.inproc_digest(now=t2 + 60)  # 仍只有 2 条
        self.assertEqual(d2_low["mood"]["state"], "normal")
        conn = self.followups_conn()
        conn.execute("INSERT INTO send_errors (ts, ids, error) VALUES (?,?,?)", (t2 - 100, "1", "err"))
        conn.commit()
        conn.close()
        self.assertEqual(self.inproc_digest(now=t2 + 120)["mood"]["state"], "low")

    def test_min_dwell_12h_and_24h_window_decay(self):
        self.update_settings(mood=True)
        self.inproc_digest()  # normal since t0
        conn = self.followups_conn()
        for k in range(3):
            conn.execute("INSERT INTO send_errors (ts, ids, error) VALUES (?,?,?)", (self.t0 + 11 * 3600 - k, "1", "err"))
        conn.commit()
        conn.close()
        # 5h 内 desired low 但最短停留不满足 -> 维持 normal
        self.assertEqual(self.inproc_digest(now=self.t0 + 5 * 3600)["mood"]["state"], "normal")
        # 满 12h：desired low 且停留满足 -> 切换并重置 since
        t_switch = self.t0 + 12 * 3600 + 1
        d_switch = self.inproc_digest(now=t_switch)
        self.assertEqual(d_switch["mood"]["state"], "low")
        conn = self.followups_conn()
        self.assertEqual(self._state(conn)["since"], t_switch)
        conn.close()
        # 错误仍在 24h 窗口内 -> 保持 low
        self.assertEqual(self.inproc_digest(now=self.t0 + 34 * 3600)["mood"]["state"], "low")
        # 超过 24h 窗口 -> 无低信号，desired normal，可切回 normal
        self.assertEqual(self.inproc_digest(now=self.t0 + 36 * 3600)["mood"]["state"], "normal")

    def test_apply_ignores_mood_field_and_stored_view(self):
        self.update_settings(mood=True)
        conn = self.followups_conn()
        board.kv_set(conn, "mood_state", json.dumps({"state": "low", "since": self.t0}))
        conn.commit()
        settings = board.load_settings()
        sv = mood.stored_view(conn, settings)
        self.assertEqual((sv["state"], sv["band"]), ("low", "low"))
        self.assertIn("有点蔫", sv["tone_hint"])
        conn.close()
        res = self.inproc_apply({"mood": [{"code": "happy"}, {"code": "annoyed"}], "notes": ["便签保留"]})
        self.assertTrue(res["ok"])
        self.assertFalse(any(x.get("where") == "mood" for x in res["skipped"]))
        conn = self.followups_conn()
        self.assertEqual(self._state(conn)["state"], "low")
        conn.close()
        # 关闭开关时 stored_view 返回 None
        self.update_settings(mood=False)
        conn = self.followups_conn()
        self.assertIsNone(mood.stored_view(conn, board.load_settings()))
        conn.close()
