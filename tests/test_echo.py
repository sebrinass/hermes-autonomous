"""系统 cron 提醒回音：无回音 1 次追问封顶、有回音闭环、兑换码不追问。"""
import json
from pathlib import Path

try:
    from helpers import SCRIPTS, TestEnv
except ImportError:
    from tests.helpers import SCRIPTS, TestEnv

WAKE = SCRIPTS / "wake.py"


class TestEcho(TestEnv):
    def _mk_echo(self, sid, job_name, ts, revisit="1h"):
        self.add_cron_fire(sid, job_name, "到点啦，该起来锻炼了，练完说一声", ts)
        self.set_now(ts + 15 * 60)
        d = self.inproc_digest()
        fire = next(c for c in d["cron_fires"] if c["fire_id"] == sid)
        self.assertEqual(fire["job_name"], job_name)
        res = self.run_json("apply", input_text=json.dumps({"add": [{
            "why": "care", "contract": "echo", "source": "cron", "fire_id": sid,
            "subject": "健身训练回音", "revisit_at": revisit, "next": revisit,
        }]}, ensure_ascii=False))
        fid = res["applied"]["added"][0]
        return fid, fire

    def test_cron_echo_no_reply_followup_once_then_cap(self):
        ts = self.t0 - 15 * 60
        fid, _ = self._mk_echo("cron-fire-a", "健身-24号下午节", ts, "1h")
        conn = self.followups_conn()
        row = conn.execute("SELECT * FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual(row["sends"], 1)
        self.assertEqual(row["source"], "cron")
        self.assertEqual(row["source_ref"], "cronfire:cron-fire-a")
        self.assertAlmostEqual(row["last_sent_at"], ts, places=1)
        self.assertIn("cron-fire-a", {r[0] for r in conn.execute("SELECT fire_id FROM seen_fires").fetchall()})

        r2 = self.run_json("apply", input_text='{"add":[{"subject":"重复","fire_id":"cron-fire-a"}]}')
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM followups").fetchone()[0], 1)
        self.assertTrue(r2["ok"])

        self.set_now(ts + 70 * 60)
        self.assertEqual(self.run_script(WAKE).stdout.strip(), "quiet")
        self.set_now(ts + 76 * 60)
        self.assertTrue(self.run_script(WAKE).stdout.strip().startswith("work "))
        s = self.run_json("send", "--ids", fid, "--text", "下午那节练了没")
        self.assertTrue(s["ok"])
        row2 = conn.execute("SELECT status, outcome, sends FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual(row2["status"], "closed")
        self.assertEqual(row2["sends"], 2)
        self.set_now(ts + 30 * 3600)
        self.assertEqual(self.run_script(WAKE).stdout.strip(), "quiet")
        conn.close()
        self.assertEqual(len(self.bot_deliver_calls()), 1)

    def test_echo_reply_closes_loop(self):
        ts = self.t0 - 15 * 60
        fid, _ = self._mk_echo("cron-fire-b", "吃药提醒", ts, "4h")
        self.set_now(ts + 3600)
        self.add_chat("已经吃过了，不用担心", ts + 1800, source="weixin", user_id="u-wx", sid="sw-b")
        d = self.inproc_digest()
        item = next(x for x in d["followups"] if x["id"] == fid)
        self.assertFalse(item["due"])
        self.assertTrue(any("已经吃过了" in r["text"] for r in item["replies_since"]))
        self.run_json("apply", input_text=json.dumps({"decisions": [{"id": fid, "action": "close", "outcome": "accepted"}]}))
        conn = self.followups_conn()
        r = conn.execute("SELECT status, outcome FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual((r["status"], r["outcome"]), ("closed", "accepted"))
        conn.close()
        self.set_now(self.t0 + 24 * 3600)
        self.assertEqual(len(self.fake_calls()), 0)

    def test_redeem_code_cron_not_followed(self):
        ts = self.t0 - 3600
        self.add_cron_fire("cron-redeem", "新番兑换码播报", "今日兑换码：XXXX，快去兑换（24点失效）", ts)
        d = self.inproc_digest()
        self.assertEqual([c["fire_id"] for c in d["cron_fires"]], ["cron-redeem"])
        res = self.inproc_apply({})
        self.assertTrue(res["ok"])
        d2 = self.inproc_digest()
        self.assertEqual(d2["cron_fires"], [])
        self.assertEqual(d2["followups"], [])
        self.assertEqual(self.fake_calls(), [])
