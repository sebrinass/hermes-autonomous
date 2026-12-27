"""v1.2 节律：每日聊天预算、charged 豁免、最小间隔、确定性抖动、digest 延后与 wake 门控。"""
import json
import sys

try:
    from helpers import ROOT, SCRIPTS, TZ, TestEnv, iso_ts
except ImportError:
    from tests.helpers import ROOT, SCRIPTS, TZ, TestEnv, iso_ts

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import board  # noqa: E402
import cadence  # noqa: E402


class TestV12Cadence(TestEnv):
    def _send_event_details(self):
        conn = self.followups_conn()
        rows = [json.loads(r[0]) for r in conn.execute("SELECT detail FROM events WHERE kind='send' ORDER BY id").fetchall()]
        conn.close()
        return rows

    def test_defaults_and_settings_helpers(self):
        d = board.DEFAULTS
        self.assertEqual(d["daily_chat_max"], 2)
        self.assertEqual(d["chat_min_gap_minutes"], 90)
        self.assertEqual(d["chat_jitter_minutes"], 45)
        self.assertIs(d["chat_ping"], True)
        self.assertEqual(d["chat_ping_idle_hours"], 6)
        self.assertEqual(d["outing_pool_max"], 6)
        self.assertEqual(d["share_weekly_caps"], {"repo": 1, "video": 2})
        self.assertEqual(d["interests"], ["天文与航天", "科技与数码新闻", "游戏与二次元", "音乐与乐器", "摄影与影像", "生活见闻与冷知识"])
        self.assertEqual(board.int_setting({"daily_chat_max": -5}, "daily_chat_max", 2, 0, 2), 0)
        self.assertEqual(board.int_setting({"daily_chat_max": 9}, "daily_chat_max", 2, 0, 2), 2)
        self.assertEqual(board.int_setting({"daily_chat_max": "x"}, "daily_chat_max", 2, 0, 2), 2)
        self.assertEqual(board.int_setting(None, "daily_chat_max", 1, 0, 2), 1)
        self.assertEqual(board.int_setting({"outing_pool_max": 1.9}, "outing_pool_max", 6, 1, 10), 1)
        self.assertEqual(board.interests_list({"interests": " 天文 , 摄影、天文,, 音乐 "}), ["天文", "摄影", "音乐"])
        self.assertEqual(board.interests_list({"interests": ["A", "", "B", "A"]}), ["A", "B"])
        self.assertEqual(len(board.interests_list({"interests": [f"t{i}" for i in range(30)]})), 20)
        self.assertEqual(board.interests_list({"interests": []}), board.DEFAULT_INTERESTS)
        copy = board.interests_list({})
        self.assertIsNot(copy, board.DEFAULT_INTERESTS)
        copy.append("X")
        self.assertNotIn("X", board.DEFAULT_INTERESTS)

    def test_daily_budget_charged_gate_and_exempt_utility_cron(self):
        self.update_settings(chat_jitter_minutes=0, chat_min_gap_minutes=0, cooldown_minutes=0, daily_chat_max=2)
        u1 = self.add_via_apply(why="utility", contract="notice", subject="正事1", revisit_at="now")
        c1 = self.add_via_apply(why="care", contract="echo", subject="非正事1", revisit_at="now")
        c2 = self.add_via_apply(why="care", contract="echo", subject="非正事2", revisit_at="now")
        c3 = self.add_via_apply(why="care", contract="echo", subject="非正事3", revisit_at="now")
        self.assertTrue(self.inproc_send(u1, "提醒正事1")["ok"])
        self.assertTrue(self.inproc_send(c1, "关心1")["ok"])
        self.assertTrue(self.inproc_send(c2, "关心2")["ok"])
        r3 = self.inproc_send(c3, "关心3")
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["refused"], "daily_budget")
        self.assertEqual(r3["error"], "blocked by daily_budget")
        self.assertEqual(r3["ids"], [c3])
        details = self._send_event_details()
        self.assertEqual([x.get("charged") for x in details], [False, True, True])
        conn = self.followups_conn()
        st = cadence.budget_state(conn, board.load_settings(), self.t0)
        conn.close()
        self.assertEqual((st["max"], st["used"], st["left"]), (2, 2, 0))
        self.assertEqual(cadence.charged_sends_today(self.followups_conn(), board.load_settings(), self.t0), 2)
        self.assertEqual(cadence.charge_gate(self.followups_conn(), board.load_settings(), self.t0), (False, "daily_budget"))

        # 预算用完：utility 正事照发（不计费）
        u2 = self.add_via_apply(why="utility", contract="notice", subject="正事2", revisit_at="now")
        self.assertTrue(self.inproc_send(u2, "提醒正事2")["ok"])
        # 系统提醒回音 origin=cron 同样豁免（初始 sends=1，再追问一次即闭环）
        c4 = self.inproc_apply({"add": [{"why": "care", "contract": "echo", "subject": "回音",
                                         "revisit_at": "now", "fire_id": "fire-v12-exempt"}]})["applied"]["added"][0]
        conn = self.followups_conn()
        row = conn.execute("SELECT origin, source, sends, status FROM followups WHERE id=?", (c4,)).fetchone()
        conn.close()
        self.assertEqual((row["origin"], row["source"], row["sends"], row["status"]), ("cron", "cron", 1, "active"))
        r4 = self.inproc_send(c4, "回音追问")
        self.assertTrue(r4["ok"], r4)
        self.assertIn(c4, r4["closed"])
        details2 = self._send_event_details()
        self.assertEqual(details2[-1].get("charged"), False)

        # daily_chat_max=0：charged 一律 daily_budget，utility 不受影响
        self.update_settings(daily_chat_max=0)
        cz = self.add_via_apply(why="curiosity", contract="notice", subject="好奇", revisit_at="now")
        uz = self.add_via_apply(why="utility", contract="notice", subject="正事零", revisit_at="now")
        rz = self.inproc_send(cz, "好奇一下")
        self.assertEqual((rz["ok"], rz["refused"]), (False, "daily_budget"))
        self.assertTrue(self.inproc_send(uz, "正事零提醒")["ok"])

    def test_daily_chat_max_one_allows_one_charged_then_refuses(self):
        self.update_settings(chat_jitter_minutes=0, chat_min_gap_minutes=0, cooldown_minutes=0, daily_chat_max=1)
        a = self.add_via_apply(why="care", contract="echo", subject="额度一", revisit_at="now")
        b = self.add_via_apply(why="care", contract="echo", subject="额度二", revisit_at="now")
        u = self.add_via_apply(why="utility", contract="notice", subject="正事不受限", revisit_at="now")
        self.assertTrue(self.inproc_send(a, "第一条非正事")["ok"])
        rb = self.inproc_send(b, "第二条非正事")
        self.assertEqual((rb["ok"], rb["refused"]), (False, "daily_budget"))
        self.assertTrue(self.inproc_send(u, "正事照发")["ok"])
        conn = self.followups_conn()
        st = cadence.budget_state(conn, board.load_settings(), self.t0)
        conn.close()
        self.assertEqual((st["max"], st["used"], st["left"]), (1, 1, 0))

    def test_chat_gap_blocks_and_send_reverted_restores_budget(self):
        self.update_settings(chat_jitter_minutes=0, chat_min_gap_minutes=60, cooldown_minutes=0, daily_chat_max=2)
        i1 = self.add_via_apply(why="care", contract="echo", subject="间隔1", revisit_at="now")
        i2 = self.add_via_apply(why="care", contract="echo", subject="间隔2", revisit_at="now")
        r1 = self.inproc_send(i1, "第一条")
        self.assertTrue(r1["ok"], r1)
        did1 = r1["delivery_id"]
        self.set_now(self.t0 + 10 * 60)
        r2 = self.inproc_send(i2, "第二条")
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["refused"], "chat_gap")
        self.assertEqual(r2["error"], "blocked by chat_gap")
        conn = self.followups_conn()
        st = cadence.budget_state(conn, board.load_settings(), self.t0 + 10 * 60)
        self.assertEqual(st["gap_ok"], False)
        self.assertEqual(st["gap_remaining_s"], 3000)
        self.assertEqual(cadence.charge_gate(conn, board.load_settings(), self.t0 + 10 * 60), (False, "chat_gap"))
        conn.close()

        self.set_now(self.t0 + 61 * 60)
        r3 = self.inproc_send(i2, "第二条稍后")
        self.assertTrue(r3["ok"], r3)
        conn = self.followups_conn()
        st2 = cadence.budget_state(conn, board.load_settings(), self.t0 + 61 * 60)
        self.assertEqual((st2["used"], st2["left"]), (2, 0))
        # send_reverted 事件里的 delivery_id 不计入预算 -> 额度回补
        board.log_event(conn, "send_reverted", {"delivery_id": did1, "ids": [i1], "result": "failed_reverted", "counted": True}, self.t0 + 62 * 60)
        conn.commit()
        st3 = cadence.budget_state(conn, board.load_settings(), self.t0 + 62 * 60)
        conn.close()
        self.assertEqual(st3["used"], 1)
        self.assertEqual(st3["left"], 1)
        self.assertEqual(cadence.charged_sends_today(self.followups_conn(), board.load_settings(), self.t0 + 62 * 60), 1)

    def test_jitter_math_and_apply_add_reschedule(self):
        self.assertEqual(cadence.jitter_seconds("k", "2026-12-24", 0), 0.0)
        self.assertEqual(cadence.jitter_seconds("k", "2026-12-24", -5), 0.0)
        vals = [cadence.jitter_seconds(f"key{i}", "2026-12-24", 45) for i in range(20)]
        self.assertTrue(all(0 <= v <= 45 * 60 for v in vals))
        self.assertEqual(vals, [cadence.jitter_seconds(f"key{i}", "2026-12-24", 45) for i in range(20)])
        self.assertGreater(len({round(v, 6) for v in vals}), 10)
        self.assertEqual(cadence.apply_jitter(1000.0, "key0", {"chat_jitter_minutes": 45}, self.t0),
                         1000.0 + cadence.jitter_seconds("key0", "2026-12-24", 45))

        self.update_settings(chat_jitter_minutes=45, chat_min_gap_minutes=0, cooldown_minutes=0)
        fid = self.add_via_apply(why="care", contract="echo", subject="抖动项", revisit_at="1h", key="k-jit")
        util = self.add_via_apply(why="utility", contract="notice", subject="正事无抖动", revisit_at="1h", key="k-util")
        cron_id = self.inproc_apply({"add": [{"why": "care", "contract": "echo", "subject": "cron回音",
                                              "revisit_at": "1h", "fire_id": "fire-jitter"}]})["applied"]["added"][0]
        conn = self.followups_conn()
        row = conn.execute("SELECT revisit_at, expires_at FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertAlmostEqual(row["revisit_at"], self.t0 + 3600 + cadence.jitter_seconds("k-jit", "2026-12-24", 45), delta=1)
        self.assertAlmostEqual(row["expires_at"] - row["revisit_at"], 7 * 86400, delta=1)
        self.assertAlmostEqual(conn.execute("SELECT revisit_at FROM followups WHERE id=?", (util,)).fetchone()[0], self.t0 + 3600, delta=1)
        self.assertAlmostEqual(conn.execute("SELECT revisit_at FROM followups WHERE id=?", (cron_id,)).fetchone()[0], self.t0 + 3600, delta=1)
        conn.close()

        self.inproc_apply({"decisions": [{"id": fid, "action": "silent", "next": "1h"}]})
        self.inproc_apply({"decisions": [{"id": util, "action": "update", "next": "2h"}]})
        conn = self.followups_conn()
        rev = conn.execute("SELECT revisit_at FROM followups WHERE id=?", (fid,)).fetchone()[0]
        self.assertAlmostEqual(rev, self.t0 + 3600 + cadence.jitter_seconds(fid, "2026-12-24", 45), delta=1)
        rev_u = conn.execute("SELECT revisit_at FROM followups WHERE id=?", (util,)).fetchone()[0]
        self.assertAlmostEqual(rev_u, self.t0 + 2 * 3600, delta=1)
        conn.close()

    def test_digest_defers_due_charged_daily_budget_and_keeps_exempt(self):
        self.update_settings(daily_chat_max=0, chat_jitter_minutes=0, chat_min_gap_minutes=0,
                             cooldown_minutes=0, chat_ping=False, reminder_echo=False, outing=False)
        care = self.add_via_apply(why="care", contract="echo", subject="到期非正事", revisit_at="now")
        util = self.add_via_apply(why="utility", contract="notice", subject="到期正事", revisit_at="now")
        d = self.inproc_digest(now=self.t0)
        self.assertEqual(d["chat_budget"]["max"], 0)
        self.assertEqual(d["chat_budget"]["used"], 0)
        self.assertEqual(d["chat_budget"]["left"], 0)
        self.assertIn("预算只是上限", d["chat_budget"]["note"])
        self.assertEqual(d["daily"]["charged_used"], 0)
        self.assertEqual(d["due_count"], 1)
        items = {x["id"]: x for x in d["followups"]}
        self.assertFalse(items[care]["due"])
        self.assertTrue(items[util]["due"])
        base = iso_ts("2026-12-25T08:00:00+08:00")
        expected = base + cadence.jitter_seconds(care, "2026-12-25", 90)
        conn = self.followups_conn()
        rev_care = conn.execute("SELECT revisit_at FROM followups WHERE id=?", (care,)).fetchone()[0]
        rev_util = conn.execute("SELECT revisit_at FROM followups WHERE id=?", (util,)).fetchone()[0]
        ev = [json.loads(r[0]) for r in conn.execute("SELECT detail FROM events WHERE kind='budget_defer'").fetchall()]
        conn.close()
        self.assertAlmostEqual(rev_care, expected, delta=1)
        self.assertAlmostEqual(rev_util, self.t0, delta=1)
        self.assertIn({"ids": [care], "reason": "daily_budget"}, ev)
        # 正事仍在 due，wake 仍会因它叫醒
        self.assertTrue(self.wake_line_at(self.t0).startswith("work "))

    def test_digest_defers_due_charged_chat_gap(self):
        self.update_settings(daily_chat_max=2, chat_min_gap_minutes=90, chat_jitter_minutes=0,
                             cooldown_minutes=0, chat_ping=False, reminder_echo=False, outing=False)
        first = self.add_via_apply(why="care", contract="echo", subject="已发", revisit_at="now")
        self.assertTrue(self.inproc_send(first, "先发一条")["ok"])
        second = self.add_via_apply(why="care", contract="echo", subject="间隔到期", revisit_at="now")
        now = self.t0 + 10 * 60
        self.set_now(now)
        d = self.inproc_digest(now=now)
        self.assertEqual(d["due_count"], 0)
        expected = now + (90 * 60 - 600) + 60 + cadence.jitter_seconds(second, "2026-12-24", 15)
        conn = self.followups_conn()
        rev = conn.execute("SELECT revisit_at FROM followups WHERE id=?", (second,)).fetchone()[0]
        ev = [json.loads(r[0]) for r in conn.execute("SELECT detail FROM events WHERE kind='budget_defer'").fetchall()]
        conn.close()
        self.assertAlmostEqual(rev, expected, delta=1)
        self.assertIn({"ids": [second], "reason": "chat_gap"}, ev)

    def test_wake_emits_defer_material_for_blocked_charged_due_then_quiet_after_digest(self):
        self.update_settings(daily_chat_max=0, chat_jitter_minutes=0, chat_ping=False,
                             reminder_echo=False, outing=False, quiet_hours="23:00-08:00")
        care = self.add_via_apply(why="care", contract="echo", subject="预算外到期", revisit_at="now")
        # 预算挡住 due 的 charged 条目：wake 输出 work（含 defer 材料）叫醒 digest 去延后，而不是静默拖到次日 08:00
        w1 = self.wake_line_at(self.t0)
        self.assertTrue(w1.startswith("work "), w1)
        self.assertEqual(self.wake_line_at(self.t0), w1, "wake must stay deterministic/read-only")
        d = self.inproc_digest(now=self.t0)
        self.assertEqual(d["due_count"], 0)
        conn = self.followups_conn()
        rev = conn.execute("SELECT revisit_at FROM followups WHERE id=?", (care,)).fetchone()[0]
        conn.close()
        self.assertAlmostEqual(rev, iso_ts("2026-12-25T08:00:00+08:00") + cadence.jitter_seconds(care, "2026-12-25", 90), delta=1)
        # digest 已把它挪到次日后，wake 恢复 quiet，不空醒
        self.assertEqual(self.wake_line_at(self.t0), "quiet")
        # 豁免正事到期仍然唤醒并出现在 due 里
        self.add_via_apply(why="utility", contract="notice", subject="豁免到期", revisit_at="now")
        self.assertTrue(self.wake_line_at(self.t0).startswith("work "))
