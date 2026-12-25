"""心情开关：默认关、开启后的加减分/回归、语气与正事不拦截。"""
import json
import sys

try:
    from helpers import SCRIPTS, TestEnv
except ImportError:
    from tests.helpers import SCRIPTS, TestEnv

sys.path.insert(0, str(SCRIPTS))
import mood  # noqa: E402


class TestMood(TestEnv):
    def test_mood_off_ignores_field_and_hard_link(self):
        self.update_settings(mood=False)
        fid = self.add_via_apply(why="utility", contract="notice", subject="交表提醒", revisit_at="now")
        self.inproc_apply({"decisions": [{"id": fid, "action": "close", "outcome": "annoyed"}], "mood": [{"code": "annoyed"}]})
        conn = self.followups_conn()
        st = conn.execute("SELECT value FROM kv WHERE key='mood_state'").fetchone()
        self.assertIsNone(st)
        conn.close()
        d = self.inproc_digest()
        self.assertIsNone(d["mood"])
        self.assertNotIn("tone_hint", d["settings_view"])

    def test_mood_events_regression_and_bands(self):
        self.update_settings(mood=True)
        d0 = self.inproc_digest()
        self.assertIsNotNone(d0["mood"])
        self.assertEqual(d0["mood"]["score"], 60.0)

        # 一轮最多扣一次分，未知 code 忽略，最多采纳 2 个
        self.inproc_apply({"mood": [{"code": "annoyed"}, {"code": "annoyed"}, {"code": "unknown_xyz"}]})
        d1 = self.inproc_digest()
        self.assertAlmostEqual(d1["mood"]["score"], 48.0, delta=0.2)

        self.inproc_apply({"mood": [{"code": "happy"}, {"code": "fun"}, {"code": "bored"}]})
        d2 = self.inproc_digest()
        # happy +7, fun +4 共 +11（第三个 bored 不采纳）
        self.assertAlmostEqual(d2["mood"]["score"], 59.0, delta=0.2)

        # outcome=annoyed 关闭首次自动扣 (-10, -5)
        fid = self.add_via_apply(why="care", contract="echo", subject="被嫌烦的关心", revisit_at="4h")
        self.inproc_apply({"decisions": [{"id": fid, "action": "close", "outcome": "annoyed"}]})
        d3 = self.inproc_digest()
        self.assertAlmostEqual(d3["mood"]["score"], 49.0, delta=0.3)

        st = {"score": 90.0, "interest": 50.0, "ts": 0.0}
        adv = mood.advance(st, 10 * 3600)
        self.assertAlmostEqual(adv["score"], 70.0, places=5)
        self.assertAlmostEqual(adv["interest"], 60.0, places=5)
        self.assertEqual(mood.band(68), "high")
        self.assertEqual(mood.band(40), "low")
        self.assertEqual(mood.band(55), "normal")
        self.assertEqual(mood.interest_band(62), "high")
        self.assertEqual(mood.interest_band(31.9), "low")

    def test_low_mood_tone_and_utility_echo_not_blocked(self):
        self.update_settings(mood=True)
        conn = self.followups_conn()
        conn.execute("INSERT OR REPLACE INTO kv (key, value) VALUES ('mood_state', ?)", (json.dumps({"score": 30.0, "interest": 20.0, "ts": self.t0}),))
        conn.commit()
        conn.close()
        u1 = self.add_via_apply(why="utility", contract="notice", subject="吃药正事", revisit_at="now")
        e1 = self.add_via_apply(why="care", contract="echo", subject="康复追问", revisit_at="now")
        d = self.inproc_digest()
        self.assertEqual(d["mood"]["band"], "low")
        self.assertIn("简短", d["mood"]["tone_hint"])
        # 两条分开过了冷却再发，低心情不拦截
        s1 = self.inproc_send(u1, "记得吃药")
        self.assertTrue(s1["ok"], s1)
        self.set_now(self.t0 + 31 * 60)
        s2 = self.inproc_send(e1, "药吃了吗，没别的")
        self.assertTrue(s2["ok"], s2)
        self.assertEqual(len(self.bot_deliver_calls()), 2)
