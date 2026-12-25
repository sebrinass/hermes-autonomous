"""自主出门：随机非打卡窗口、同窗口只消耗一次、延迟 1~2 天分享与 3 天过期。"""
import datetime as dt
import json
import sys

try:
    from helpers import SCRIPTS, TZ, TestEnv
except ImportError:
    from tests.helpers import SCRIPTS, TZ, TestEnv

sys.path.insert(0, str(SCRIPTS))
import board  # noqa: E402
from gates import outing_day_plan  # noqa: E402

WAKE = SCRIPTS / "wake.py"


class TestOuting(TestEnv):
    def test_plan_deterministic_zero_days_and_varied_times(self):
        s = dict(board.DEFAULTS)
        for d in range(20, 31):
            ds = f"2026-12-{d}"
            plan = outing_day_plan(ds, s)
            self.assertEqual(plan, outing_day_plan(ds, s))
            self.assertLessEqual(len(plan), int(s.get("outing_max_per_day") or 3))
            for i in range(len(plan) - 1):
                self.assertGreaterEqual(plan[i + 1][1] - plan[i][1], 3 * 3600)
            for _, ts in plan:
                local = dt.datetime.fromtimestamp(ts, TZ)
                self.assertIn(local.minute, (0, 15, 30, 45))
                self.assertTrue(9 <= local.hour and (local.hour < 21 or local.minute <= 30))
        plans = [outing_day_plan(f"2026-12-{d}", s) for d in range(20, 31)]
        counts = [len(p) for p in plans]
        self.assertIn(0, counts)
        self.assertTrue(any(c >= 1 for c in counts), counts)
        times = {dt.datetime.fromtimestamp(ts, TZ).strftime("%H:%M") for p in plans for _, ts in p}
        self.assertGreater(len(times), 3)

    def test_open_window_consumed_once_and_night_blocked(self):
        self.update_settings(outing=True)
        self.update_settings(outing_salt="test-salt-default")
        s = board.load_settings()
        plan = outing_day_plan("2026-12-21", s)
        self.assertTrue(plan)
        wid, start_ts = plan[0]
        self.set_now(start_ts + 60)

        w1 = self.run_script(WAKE).stdout.strip()
        w2 = self.run_script(WAKE).stdout.strip()
        self.assertTrue(w1.startswith("work "))
        self.assertEqual(w1, w2)

        d1 = self.inproc_digest()
        self.assertEqual(d1["outing"]["go"], True)
        self.assertEqual(d1["outing"]["window_id"], wid)
        # 不 apply 也不会再次触发同一窗口
        d2 = self.inproc_digest()
        self.assertIsNone(d2["outing"])
        self.assertNotEqual(self.run_script(WAKE).stdout.strip(), w1)

        night_ts = dt.datetime(2026, 12, 21, 23, 30, tzinfo=TZ).timestamp()
        self.set_now(night_ts)
        dn = self.inproc_digest()
        self.assertTrue(dn["night"])
        self.assertIsNone(dn["outing"])
        self.assertEqual(self.run_script(WAKE).stdout.strip(), "quiet")

    def test_min_gap_blocks_close_window(self):
        self.update_settings(outing=True)
        self.update_settings(outing_salt="test-salt-default")
        s = board.load_settings()
        plan = next((p for p in (outing_day_plan(f"2026-12-{d}", s) for d in range(20, 32)) if len(p) >= 2), [])
        self.assertGreaterEqual(len(plan), 2)
        now = plan[1][1] + 60
        conn = self.followups_conn()
        board.kv_set(conn, "consumed_windows", json.dumps({plan[0][0]: plan[1][1] - 3600}))
        conn.commit()
        conn.close()
        self.set_now(now)
        self.assertIsNone(self.inproc_digest()["outing"])

    def test_delayed_share_and_3day_expiry(self):
        fid = self.add_via_apply(why="share", contract="notice", subject="一个有趣的帖子", quote="真实原文", revisit_at="+1d")
        conn = self.followups_conn()
        row = conn.execute("SELECT * FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual(row["contract"], "notice")
        self.assertAlmostEqual(row["expires_at"] - row["revisit_at"], 3 * 86400, delta=5)
        rev = row["revisit_at"]

        # 当天不到点：不在 due 里，不因它发出
        self.set_now(self.t0 + 8 * 3600)
        d = self.inproc_digest()
        self.assertFalse(next(x for x in d["followups"] if x["id"] == fid)["due"])
        self.assertEqual(self.run_script(WAKE).stdout.strip(), "quiet")
        self.assertEqual(self.bot_deliver_calls(), [])

        # 第二天到点：发一次自动闭环，绝不追问
        self.set_now(rev + 60)
        d2 = self.inproc_digest()
        self.assertTrue(next(x for x in d2["followups"] if x["id"] == fid)["due"])
        s1 = self.run_json("send", "--ids", fid, "--text", "昨天刷到一个挺好玩的东西，跟你说说")
        self.assertTrue(s1["ok"])
        r1 = conn.execute("SELECT status, outcome, sends FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual((r1["status"], r1["outcome"], r1["sends"]), ("closed", "sent_once", 1))

        # 见闻超过 3 天自动过期
        cid = self.add_via_apply(why="curiosity", contract="notice", subject="旧话题", revisit_at="+1d")
        crow = conn.execute("SELECT * FROM followups WHERE id=?", (cid,)).fetchone()
        self.set_now(crow["expires_at"] + 120)
        d3 = self.inproc_digest()
        self.assertNotIn(cid, [x["id"] for x in d3["followups"]])
        c_after = conn.execute("SELECT status, outcome FROM followups WHERE id=?", (cid,)).fetchone()
        self.assertEqual((c_after["status"], c_after["outcome"]), ("closed", "expired"))
        conn.close()
