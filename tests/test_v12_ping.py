"""v1.2 纯闲聊 ping：确定性窗口、空闲/预算前置、send --ping 各分支与 digest/wake 集成。"""
import datetime as dt
import hashlib
import json
import re
import sys

try:
    from helpers import SCRIPTS, TZ, TestEnv
except ImportError:
    from tests.helpers import SCRIPTS, TZ, TestEnv

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import board  # noqa: E402
import cadence  # noqa: E402
import intake  # noqa: E402


def _find_ping_day(settings, start="2026-12-24", want=1, days=90):
    d0 = dt.date.fromisoformat(start)
    for i in range(days):
        ds = (d0 + dt.timedelta(days=i)).isoformat()
        plan = cadence.ping_day_plan(ds, settings)
        if len(plan) >= want:
            return ds, plan
    raise AssertionError("no ping day found")


class TestV12Ping(TestEnv):
    def inproc_ping(self, text, now=None):
        import sender
        conn = board.connect()
        try:
            return sender.send_ping(conn, board.load_settings(), text, board.now_ts() if now is None else now)
        finally:
            conn.close()

    def test_ping_plan_deterministic_zero_to_two_and_gap(self):
        s = dict(board.DEFAULTS)
        s["outing_salt"] = "v12-ping-salt"
        counts, times = set(), set()
        d0 = dt.date(2027, 1, 1)
        for i in range(60):
            ds = (d0 + dt.timedelta(days=i)).isoformat()
            plan = cadence.ping_day_plan(ds, s)
            self.assertEqual(plan, cadence.ping_day_plan(ds, s))
            self.assertLessEqual(len(plan), 2)
            counts.add(len(plan))
            for j, (wid, ts) in enumerate(plan):
                self.assertEqual(wid, f"{ds}-p{j}")
                local = dt.datetime.fromtimestamp(ts, TZ)
                self.assertIn(local.minute, (0, 15, 30, 45))
                hm = local.hour * 60 + local.minute
                self.assertTrue(9 * 60 <= hm <= 21 * 60 + 45, local)
                times.add(local.strftime("%H:%M"))
            if len(plan) == 2:
                self.assertGreaterEqual(plan[1][1] - plan[0][1], 4 * 3600)
        self.assertEqual(counts, {0, 1, 2})
        self.assertGreater(len(times), 10)

    def test_last_owner_message_ts_filters_noise_and_is_owner_only(self):
        self.assertEqual(intake.last_owner_message_ts(board.load_settings(), self.t0), 0.0)
        self.add_chat("主人最近一句", self.t0 - 3600, source="weixin", user_id="wx-owner", sid="s-owner-msg")
        self.add_session("s-cron-noise", source="cron", user_id="cron-owner", chat_type="dm", started_at=self.t0 - 100)
        self.add_message("s-cron-noise", "user", "cron 内部消息", self.t0 - 10)
        self.add_message("s-owner-msg", "user", "[后台留意递话 · 系统内部]", self.t0 - 5)
        self.assertAlmostEqual(intake.last_owner_message_ts(board.load_settings(), self.t0), self.t0 - 3600, delta=1)
        self.add_chat("更新的一句", self.t0 - 120, source="qqbot", user_id="qq-owner", sid="s-owner-msg2")
        self.assertAlmostEqual(intake.last_owner_message_ts(board.load_settings(), self.t0), self.t0 - 120, delta=1)

    def test_open_ping_window_preconditions_and_consume_once(self):
        self.update_settings(outing_salt="v12-ping-salt", chat_ping=True, chat_min_gap_minutes=0,
                             chat_jitter_minutes=0, cooldown_minutes=0)
        s = board.load_settings()
        ds, plan = _find_ping_day(s, "2026-12-25", 1)
        wid, wts = plan[0]
        now = wts + 60
        self.set_now(now)
        conn = board.connect()
        try:
            # 夜间 / 开关关 / 静默 均不给窗口
            night_s = dict(s, quiet_hours="00:00-23:59")
            self.assertIsNone(cadence.open_ping_window(conn, night_s, now, consume=False))
            self.assertIsNone(cadence.open_ping_window(conn, dict(s, chat_ping=False), now, consume=False))
            board.set_silence(conn, now + 3600, "test", "model")
            self.assertIsNone(cadence.open_ping_window(conn, s, now, consume=False))
            board.set_silence(conn, 0, "", "model")
            conn.commit()
            # 空闲足够：wake(consume=False) 不消耗；digest(consume=True) 只消耗一次
            self.assertEqual(cadence.open_ping_window(conn, s, now, consume=False), wid)
            self.assertEqual(cadence.open_ping_window(conn, s, now, consume=False), wid)
            self.assertNotIn(wid, board.kv_json(conn, "consumed_pings", {}) or {})
            self.assertEqual(cadence.open_ping_window(conn, s, now, consume=True), wid)
            self.assertIn(wid, board.kv_json(conn, "consumed_pings", {}))
            self.assertIsNone(cadence.open_ping_window(conn, s, now, consume=True))
            # 窗口有效期 15 分钟外不给
            self.assertIsNone(cadence.open_ping_window(conn, s, wts + 901, consume=False))
        finally:
            conn.close()

    def test_open_ping_window_idle_budget_gap_rules(self):
        self.update_settings(outing_salt="v12-ping-salt", chat_ping=True, chat_min_gap_minutes=0,
                             chat_jitter_minutes=0, cooldown_minutes=0, daily_chat_max=2)
        s = board.load_settings()
        ds, plan = _find_ping_day(s, "2026-12-25", 1)
        wid, wts = plan[0]
        now = wts + 60
        self.set_now(now)
        conn = board.connect()
        try:
            # last_send 在 6h 内 -> 不给
            board.kv_set(conn, "last_send", repr(now - 5 * 3600))
            conn.commit()
            self.assertIsNone(cadence.open_ping_window(conn, s, now, consume=False))
            # last_send 早于 6h -> 给
            board.kv_set(conn, "last_send", repr(now - 6 * 3600 - 1))
            conn.commit()
            self.assertEqual(cadence.open_ping_window(conn, s, now, consume=False), wid)
            # 主人最近消息在 6h 内 -> 不给；清除后恢复
            self.add_chat("刚聊过", now - 5 * 3600, source="weixin", user_id="wx-ping", sid="s-ping-idle")
            self.assertIsNone(cadence.open_ping_window(conn, s, now, consume=False))
            import sqlite3
            sc = sqlite3.connect(str(self.db_file))
            sc.execute("DELETE FROM messages WHERE session_id='s-ping-idle'")
            sc.commit()
            sc.close()
            self.assertEqual(cadence.open_ping_window(conn, s, now, consume=False), wid)
            # 预算用完或间隔不足 -> 不给
            self.assertIsNone(cadence.open_ping_window(conn, dict(s, daily_chat_max=0), now, consume=False))
            board.log_event(conn, "send", {"ids": [1], "charged": True, "delivery_id": "a" * 32}, now - 600)
            conn.commit()
            self.assertIsNone(cadence.open_ping_window(conn, dict(s, daily_chat_max=2, chat_min_gap_minutes=90), now, consume=False))
        finally:
            conn.close()

    def test_send_ping_cli_success_and_invalid_args(self):
        self.update_settings(chat_jitter_minutes=0, chat_min_gap_minutes=0, cooldown_minutes=0, daily_chat_max=2)
        self.set_bot_mode("settled", reply="最近在忙点小事，你呢")
        res = self.run_json("send", "--ping", "--text", "好久没聊了，随口问问最近在忙啥")
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["ping"])
        self.assertEqual(res["via"], "bot_chat")
        self.assertIsNotNone(re.fullmatch(r"[0-9a-f]{32}", res["delivery_id"]), res["delivery_id"])
        self.assertEqual(res["main_reply"], "最近在忙点小事，你呢")
        calls = self.bot_deliver_calls()
        self.assertEqual(len(calls), 1)
        self.assertIn("纯闲聊，不是主人发来的", calls[0]["message"])
        self.assertIn("好久没聊了，随口问问最近在忙啥", calls[0]["message"])
        self.assertEqual(calls[0]["delivery_id"], res["delivery_id"])
        conn = self.followups_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM followups").fetchone()[0], 0)
        self.assertEqual(board.kv_get(conn, "last_send"), repr(self.t0))
        ev = [json.loads(r[0]) for r in conn.execute("SELECT detail FROM events WHERE kind='send'").fetchall()]
        self.assertEqual(len(ev), 1)
        d = ev[0]
        self.assertIs(d["ping"], True)
        self.assertIs(d["charged"], True)
        self.assertEqual(d["via"], "bot_chat")
        self.assertEqual(d["delivery_id"], res["delivery_id"])
        self.assertEqual(d["text"], "最近在忙点小事，你呢")
        self.assertEqual(d["message_id"], "botchat:" + res["delivery_id"])
        self.assertEqual(cadence.charged_sends_today(conn, board.load_settings(), self.t0), 1)
        conn.close()

        p_empty = self.run_cli("send", "--ping", "--text", "   ")
        self.assertEqual(p_empty.returncode, 1)
        self.assertFalse(json.loads(p_empty.stdout)["ok"])
        p_ids = self.run_cli("send", "--ping", "--ids", "1", "--text", "有id")
        self.assertNotEqual(p_ids.returncode, 0)
        self.assertEqual(json.loads(p_ids.stdout)["error"], "invalid args: --ping takes no --ids")
        self.assertEqual(len(self.bot_deliver_calls()), 1)

    def test_send_ping_refused_daily_budget_and_chat_gap(self):
        self.update_settings(chat_jitter_minutes=0, chat_min_gap_minutes=0, cooldown_minutes=0, daily_chat_max=0)
        self.set_bot_mode("settled", reply="不该发出")
        r = self.inproc_ping("在吗")
        self.assertFalse(r["ok"])
        self.assertEqual(r["refused"], "daily_budget")
        self.assertEqual(r["error"], "blocked by daily_budget")
        self.assertEqual(self.bot_deliver_calls(), [])
        conn = self.followups_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE kind='send'").fetchone()[0], 0)
        self.assertIsNone(board.kv_get(conn, "last_send"))
        conn.close()

        self.update_settings(daily_chat_max=2, chat_min_gap_minutes=90)
        conn = self.followups_conn()
        board.log_event(conn, "send", {"ids": [1], "charged": True, "delivery_id": "b" * 32}, self.t0 - 600)
        conn.commit()
        conn.close()
        r2 = self.inproc_ping("隔了十分钟在吗")
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["refused"], "chat_gap")
        self.assertEqual(r2["error"], "blocked by chat_gap")
        self.assertEqual(self.bot_deliver_calls(), [])

    def test_send_ping_main_silent_no_send_event_no_last_send(self):
        self.update_settings(chat_jitter_minutes=0, chat_min_gap_minutes=0, cooldown_minutes=0)
        self.set_bot_mode("silent")
        r = self.inproc_ping("主会话不想回")
        self.assertFalse(r["ok"])
        self.assertEqual(r["refused"], "main_silent")
        self.assertIsNotNone(re.fullmatch(r"[0-9a-f]{32}", r["delivery_id"]))
        conn = self.followups_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE kind='send'").fetchone()[0], 0)
        self.assertIsNone(board.kv_get(conn, "last_send"))
        err = conn.execute("SELECT error FROM send_errors ORDER BY id DESC LIMIT 1").fetchone()[0]
        self.assertIn("main_silent: settled without valid reply", err)
        self.assertEqual(cadence.charged_sends_today(conn, board.load_settings(), self.t0), 0)
        conn.close()

    def test_send_ping_queued_and_pending_receipts_empty_ids_reconcile(self):
        self.update_settings(chat_jitter_minutes=0, chat_min_gap_minutes=0, cooldown_minutes=0, daily_chat_max=2)
        self.set_bot_mode("queued")
        r1 = self.inproc_ping("排队闲聊一")
        self.assertTrue(r1["ok"] and r1["queued"] and r1["ping"], r1)
        did1 = r1["delivery_id"]
        conn = self.followups_conn()
        pend = board.kv_json(conn, "pending_receipts", {})
        self.assertEqual(pend[did1], {"ids": [], "ts": self.t0, "state": "pending", "next_arg": None,
                                      "counted": False, "ping": True})
        self.assertEqual(board.kv_get(conn, "last_send"), repr(self.t0))
        ev = [json.loads(x[0]) for x in conn.execute("SELECT detail FROM events WHERE kind='send'").fetchall()]
        self.assertEqual(len(ev), 1)
        self.assertIs(ev[0]["queued_only"], True)
        self.assertIs(ev[0]["ping"], True)
        self.assertIs(ev[0]["charged"], True)
        self.assertEqual(ev[0]["delivery_id"], did1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM followups").fetchone()[0], 0)
        self.assertEqual(cadence.charged_sends_today(conn, board.load_settings(), self.t0), 1)
        conn.close()

        self.set_receipt(did1, {"status": "settled", "admission_id": "a1", "reply": "补一句回复"})
        self.set_now(self.t0 + 60)
        d = self.inproc_digest(now=self.t0 + 60)
        self.assertIsInstance(d, dict)
        conn = self.followups_conn()
        self.assertEqual(board.kv_json(conn, "pending_receipts", {})[did1]["result"], "settled")
        self.assertEqual(board.kv_json(conn, "pending_receipts", {})[did1]["state"], "done")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM followups").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE kind='send'").fetchone()[0], 1)
        conn.close()

        # 失败终态：ids=[] 对账不崩，send_reverted 保留 delivery_id，预算回补
        self.set_now(self.t0 + 3600)
        self.set_bot_mode("queued")
        r2 = self.inproc_ping("排队闲聊二")
        did2 = r2["delivery_id"]
        self.assertNotEqual(did2, did1)
        self.set_receipt(did2, {"status": "failed", "admission_id": "a2", "error": "late fail"})
        self.set_now(self.t0 + 3660)
        self.inproc_digest(now=self.t0 + 3660)
        conn = self.followups_conn()
        pend2 = board.kv_json(conn, "pending_receipts", {})[did2]
        self.assertEqual((pend2["state"], pend2["result"]), ("done", "failed_reverted"))
        rev = [json.loads(x[0]) for x in conn.execute("SELECT detail FROM events WHERE kind='send_reverted'").fetchall()]
        self.assertTrue(any(x.get("delivery_id") == did2 for x in rev), rev)
        self.assertEqual(cadence.charged_sends_today(conn, board.load_settings(), self.t0 + 3660), 1)
        conn.close()

    def test_send_ping_ambiguous_and_failure(self):
        self.update_settings(chat_jitter_minutes=0, chat_min_gap_minutes=0, cooldown_minutes=0, daily_chat_max=2)
        self.set_bot_mode("exception")
        r = self.inproc_ping("异常闲聊")
        self.assertFalse(r["ok"])
        self.assertTrue(r["ambiguous"])
        did = r["delivery_id"]
        conn = self.followups_conn()
        pend = board.kv_json(conn, "pending_receipts", {})
        self.assertEqual(pend[did], {"ids": [], "ts": self.t0, "state": "pending", "next_arg": None,
                                     "counted": False, "ping": True})
        self.assertIsNone(board.kv_get(conn, "last_send"))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE kind='send'").fetchone()[0], 0)
        amb = [json.loads(x[0]) for x in conn.execute("SELECT detail FROM events WHERE kind='send_ambiguous'").fetchall()]
        self.assertEqual(len(amb), 1)
        self.assertIs(amb[0]["ping"], True)
        self.assertIs(amb[0]["charged"], True)
        self.assertEqual(amb[0]["delivery_id"], did)
        err = conn.execute("SELECT error FROM send_errors ORDER BY id DESC LIMIT 1").fetchone()[0]
        self.assertIn("ambiguous_deliver", err)
        conn.close()

        self.set_receipt(did, {"status": "failed", "admission_id": "af", "error": "failed late"})
        self.set_now(self.t0 + 60)
        self.inproc_digest(now=self.t0 + 60)
        conn = self.followups_conn()
        self.assertEqual(board.kv_json(conn, "pending_receipts", {})[did]["result"], "failed_reverted")
        conn.close()

        self.set_now(self.t0 + 3600)
        self.set_bot_mode("predial")
        r2 = self.inproc_ping("预拨失败")
        self.assertFalse(r2["ok"])
        self.assertFalse(r2.get("ambiguous"))
        self.assertIn("delivery_id", r2)
        conn = self.followups_conn()
        self.assertGreaterEqual(conn.execute("SELECT COUNT(*) FROM send_errors").fetchone()[0], 2)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE kind='send'").fetchone()[0], 0)
        conn.close()

    def test_ping_window_digest_and_wake_readonly(self):
        self.update_settings(outing_salt="v12-ping-salt", chat_ping=True, chat_min_gap_minutes=0,
                             chat_jitter_minutes=0, cooldown_minutes=0, daily_chat_max=2, outing=False)
        s = board.load_settings()
        ds, plan = _find_ping_day(s, "2026-12-25", 1)
        wid, wts = plan[0]
        now = wts + 60
        self.set_now(now)
        db_file = board.db_path()
        before = hashlib.sha256(db_file.read_bytes()).hexdigest()
        w = self.wake_line_at(now)
        after = hashlib.sha256(db_file.read_bytes()).hexdigest()
        self.assertTrue(w.startswith("work "), w)
        self.assertEqual(before, after, "wake.py must stay read-only with ping windows")
        conn = self.followups_conn()
        self.assertNotIn(wid, board.kv_json(conn, "consumed_pings", {}) or {})
        conn.close()
        d = self.inproc_digest(now=now)
        self.assertEqual(d["ping"], {"go": True, "window_id": wid})
        self.assertEqual(d["mode"], "review")
        self.assertIn("chat_budget", d)
        self.assertEqual(d["chat_budget"]["max"], 2)
        d2 = self.inproc_digest(now=now)
        self.assertIsNone(d2["ping"])
        self.assertEqual(self.wake_line_at(now), "quiet")

    def test_send_ping_refused_when_chat_ping_disabled(self):
        self.update_settings(chat_ping=False, chat_jitter_minutes=0, chat_min_gap_minutes=0, cooldown_minutes=0)
        self.set_bot_mode("settled", reply="不该发出")
        r = self.inproc_ping("在吗")
        self.assertFalse(r["ok"])
        self.assertEqual(r["refused"], "chat_ping_off")
        self.assertEqual(self.bot_deliver_calls(), [])
        conn = self.followups_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE kind='send'").fetchone()[0], 0)
        conn.close()
