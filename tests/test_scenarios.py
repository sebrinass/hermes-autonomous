"""多日时间线端到端模拟（4 个剧本）并输出可读中文报告。"""
import datetime as dt
import json
import os
import sys

try:
    from helpers import SCRIPTS, TZ, TestEnv, iso_ts
except ImportError:
    from tests.helpers import SCRIPTS, TZ, TestEnv, iso_ts

sys.path.insert(0, str(SCRIPTS))
import board  # noqa: E402
from gates import outing_day_plan  # noqa: E402

WAKE = SCRIPTS / "wake.py"
REPORT = []


def _fmt(ts):
    return dt.datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M")


class TestScenarios(TestEnv):
    def test_01_scenario_a_cron_echo_cap(self):
        REPORT.append("【剧本 A】系统 cron 提醒 → 无回音 → 追问一次 → 代码封顶")
        t_cron = iso_ts("2026-12-24T16:00:00+08:00")
        self.add_cron_fire("fa-1600", "健身-24号下午节", "四点到了，起来动一下，练完说一声", t_cron)
        t = self.set_now(t_cron + 15 * 60)
        REPORT.append(f"  {_fmt(t_cron)} 系统 cron「健身-24号下午节」发出提醒")
        d = self.inproc_digest()
        self.assertEqual(d["cron_fires"][0]["fire_id"], "fa-1600")
        res = self.run_json("apply", input_text=json.dumps({"add": [{
            "why": "care", "contract": "echo", "fire_id": "fa-1600", "source": "cron",
            "subject": "下午健身课", "revisit_at": "2026-12-24T17:00:00+08:00"}]}))
        fid = res["applied"]["added"][0]
        REPORT.append(f"  {_fmt(t)} 插件醒来识别 → 建 echo #{fid}（sends=1, revisit_at=17:00）")

        t = self.set_now(t_cron + 3600)
        w = self.run_script(WAKE).stdout.strip()
        self.assertTrue(w.startswith("work "), w)
        s = self.run_json("send", "--ids", fid, "--text", "下午那节练了没？")
        self.assertTrue(s["ok"])
        REPORT.append(f"  {_fmt(t)} 门卫叫醒 {w} → 发出追问「下午那节练了没？」→ sends=2 自动闭环")

        t2 = self.set_now(t_cron + 26 * 3600)
        w2 = self.run_script(WAKE).stdout.strip()
        self.assertEqual(w2, "quiet")
        REPORT.append(f"  {_fmt(t2)} 到第二天仍不再因它叫醒/发送（状态 closed, outcome=max_checks）")

    def test_02_scenario_b_reply_closes(self):
        REPORT.append("【剧本 B】提醒后有回音 → 看 replies_since → 立即闭环不再追问")
        t_cron = iso_ts("2026-12-24T16:00:00+08:00")
        self.add_cron_fire("fb-1600", "吃药提醒", "到点吃药啦，吃完说一声", t_cron)
        self.set_now(t_cron + 600)
        d = self.inproc_digest()
        self.assertEqual(len(d["cron_fires"]), 1)
        fid = self.run_json("apply", input_text=json.dumps({"add": [{
            "why": "care", "contract": "echo", "fire_id": "fb-1600", "subject": "吃药回音", "revisit_at": "4h"}]}))["applied"]["added"][0]
        REPORT.append(f"  {_fmt(t_cron)} cron 发吃药提醒 → {_fmt(t_cron + 600)} 建 echo #{fid}（revisit_at=+4h）")

        self.set_now(t_cron + 3600)
        self.add_chat("吃过了，刚吃完", t_cron + 3500, source="weixin", user_id="u-wx", gateway=True, oob=True, sid="wb")
        t = self.t0
        t = iso_ts("2026-12-24T18:00:00+08:00")
        self.set_now(t)
        d2 = self.inproc_digest()
        item = next(x for x in d2["followups"] if x["id"] == fid)
        self.assertTrue(any("吃过了" in r["text"] and r["src"] == "weixin" for r in item["replies_since"]))
        REPORT.append(f"  {_fmt(t_cron + 3500)} 微信收到「吃过了，刚吃完」→ {_fmt(t)} digest replies_since 带出原话 → apply close(accepted)")
        self.run_json("apply", input_text=json.dumps({"decisions": [{"id": fid, "action": "close", "outcome": "accepted"}]}))
        self.assertEqual(self.bot_deliver_calls(), [])
        t_end = self.set_now(t_cron + 24 * 3600)
        self.assertEqual(self.run_script(WAKE).stdout.strip(), "quiet")
        REPORT.append(f"  {_fmt(t_end)} 后续 24 小时未因它发送任何消息")

    def test_03_scenario_c_redeem_and_multichannel(self):
        REPORT.append("【剧本 C】兑换码 cron 不追问 + 微信/QQ/App 多通道汇总")
        t_cron = iso_ts("2026-12-24T20:00:00+08:00")
        self.add_cron_fire("fc-code", "新番兑换码播报", "今晚兑换码：STAR2026", t_cron)
        self.set_now(t_cron + 120)
        self.add_chat("我 QQ 上说：周末想去爬山", t_cron + 20, source="qqbot", user_id="u-qq", gateway=True, sid="cq")
        self.add_chat("我微信上说：刚吃完饭", t_cron + 40, source="weixin", user_id="u-wx", gateway=True, oob=True, sid="cw")
        self.add_chat("我在 app 里说：明天早点起", t_cron + 60, source="local", user_id="uid:1000", sid="cl")
        d = self.inproc_digest()
        srcs = {m["src"] for m in d["messages"]}
        self.assertTrue({"weixin", "qqbot"}.issubset(srcs), srcs)
        self.assertTrue(any(m["src"] == "local" and "明天早点起" in m["text"] for m in d["messages"]), d["messages"])
        self.assertEqual(len(d["cron_fires"]), 1)
        self.inproc_apply({})
        d2 = self.inproc_digest()
        self.assertEqual(d2["cron_fires"], [])
        self.assertEqual(self.bot_deliver_calls(), [])
        REPORT.append(f"  {_fmt(t_cron)} 兑换码播报未建 echo，apply 后不再出现；同一次 digest 收到来源 {sorted(srcs)} 的消息")

    def test_04_scenario_d_mood_outing_delayed_share(self):
        REPORT.append("【剧本 D】心情开关 + 非打卡随机出门 + 延迟 1 天分享 + 低心情不挡正事")
        self.update_settings(mood=True, outing=True)
        self.update_settings(outing_salt="test-salt-default")
        s = board.load_settings()
        dates = []
        counts = []
        times = set()
        cur = dt.date(2026, 12, 24)
        max_per = int(s.get("outing_max_per_day") or 3)
        for i in range(10):
            ds = (cur + dt.timedelta(days=i)).isoformat()
            p = outing_day_plan(ds, s)
            self.assertEqual(p, outing_day_plan(ds, s), "same salt + date must be reproducible")
            for j in range(len(p) - 1):
                self.assertGreaterEqual(p[j + 1][1] - p[j][1], 3 * 3600)
            dates.append(ds)
            counts.append(len(p))
            times.update(dt.datetime.fromtimestamp(ts, TZ).strftime("%H:%M") for _, ts in p)
        self.assertTrue(all(0 <= c <= max_per for c in counts), counts)
        self.assertIn(0, counts)
        self.assertTrue(any(1 <= c <= max_per for c in counts))
        REPORT.append(f"  连续 10 天每天窗口数：{counts}（含 0 窗口日，随机时刻集合 {sorted(times)}，非固定打卡）")

        # 找一个 12-25 后的开放窗口
        target_day = next(d for d in dates if outing_day_plan(d, s))
        wid, wts = outing_day_plan(target_day, s)[0]
        self.set_now(wts + 30)
        d = self.inproc_digest()
        self.assertTrue(d["outing"]["go"])
        self.assertIsNotNone(d["mood"])
        res = self.run_json("apply", input_text=json.dumps({
            "add": [{"why": "share", "contract": "notice", "origin": "outing", "share_kind": "other",
                     "subject": "路边猫咖的新品种猫",
                     "quote": "真实摘录：店里来了一只异瞳白猫", "revisit_at": "+1d", "hint": "像随口聊天一样讲给他听"}]}))
        fid = res["applied"]["added"][0]
        conn = self.followups_conn()
        rev = conn.execute("SELECT revisit_at FROM followups WHERE id=?", (fid,)).fetchone()[0]
        conn.close()
        self.assertEqual(len(self.bot_deliver_calls()), 0)
        REPORT.append(f"  {_fmt(wts)} 窗口触发出门 → 带回 1 件见闻 #{fid}（revisit_at=+1d，当天未立刻发送）")

        self.set_now(rev + 60)
        d2 = self.inproc_digest()
        self.assertTrue(next(x for x in d2["followups"] if x["id"] == fid)["due"])
        s1 = self.run_json("send", "--ids", fid, "--text", "跟你说，昨天看到一家猫咖有只异瞳白猫，特别好看")
        self.assertTrue(s1["ok"])
        REPORT.append(f"  {_fmt(rev + 60)} 第二天到点后进入 due → 分享一次 → notice 自动闭环（不再追问）")

        # 低心情（近 24h 三次发送失败）utility 照常发（当前时间已超过上次发送 30 分钟冷却）
        now_low = rev + 3600
        self.set_now(now_low)
        conn = self.followups_conn()
        for k in range(3):
            conn.execute("INSERT INTO send_errors (ts, ids, error) VALUES (?,?,?)", (now_low - 100 - k, "1", "simulated"))
        conn.commit()
        conn.close()
        u = self.add_via_apply(why="utility", contract="notice", subject="交水电费提醒", revisit_at="now")
        dm = self.inproc_digest()
        self.assertEqual(dm["mood"]["band"], "low")
        s2 = self.run_json("send", "--ids", u, "--text", "该交水电费了")
        self.assertTrue(s2["ok"])
        REPORT.append(f"  {_fmt(now_low)} 低心情（band=low, tone_hint={dm['mood']['tone_hint']}）→ 正事提醒仍正常发出")

    def test_99_print_report(self):
        self.assertTrue(any("剧本 A" in x for x in REPORT))
        self.assertTrue(any("剧本 D" in x for x in REPORT))
        text = "多日端到端模拟时间线报告\n" + "\n".join(REPORT)
        out = os.environ.get("HA_TIMELINE_OUT")
        if out:
            with open(out, "w", encoding="utf-8") as f:
                f.write(text + "\n")
        print("\n" + text)
