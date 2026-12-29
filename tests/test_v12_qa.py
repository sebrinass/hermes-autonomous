"""QA 独立挑刺回归（v1.2）：节律唤醒延后、抖动边界、计费回滚、脏配置、见闻池/迁移、纯闲聊、慢心情性能、只读 wake、文档示例逐条执行、10 天节律模拟。"""
import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
from unittest import mock

try:
    from helpers import ROOT, SCRIPTS, TZ, TestEnv, iso_ts
except ImportError:
    from tests.helpers import ROOT, SCRIPTS, TZ, TestEnv, iso_ts

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import applylane  # noqa: E402
import board  # noqa: E402
import cadence  # noqa: E402
import gates  # noqa: E402
import intake  # noqa: E402
import mainlane  # noqa: E402
import mood  # noqa: E402
import review  # noqa: E402
import sender  # noqa: E402
from wake import wake_line  # noqa: E402

DAY = 86400


class TestV12QaCadence(TestEnv):
    def _digest(self, now):
        conn = board.connect()
        try:
            return review.build_digest(conn, board.load_settings(), now)
        finally:
            conn.close()

    def test_budget_exhausted_defers_with_jitter_not_next_day_0800_sharp(self):
        self.update_settings(daily_chat_max=2, chat_min_gap_minutes=0, chat_jitter_minutes=0, cooldown_minutes=0,
                             chat_ping=False, reminder_echo=False, outing=False, mood=False)
        a = self.add_via_apply(why="curiosity", contract="notice", subject="甲", revisit_at="now")
        b = self.add_via_apply(why="curiosity", contract="notice", subject="乙", revisit_at="now")
        self.assertTrue(self.inproc_send(a, "第一条")["ok"])
        self.assertTrue(self.inproc_send(b, "第二条")["ok"])
        c = self.add_via_apply(why="care", contract="echo", subject="丙预算外到期", revisit_at="now")
        self.assertEqual(cadence.charged_sends_today(self.followups_conn(), board.load_settings(), self.t0), 2)
        self.assertTrue(self.wake_line_at(self.t0).startswith("work "), "gate blocked due charged must wake digest to defer")
        d = self._digest(self.t0)
        self.assertEqual(d["mode"], "quiet")
        self.assertEqual(d["followups"][-1]["due"], False)
        self.assertEqual(self.wake_line_at(self.t0), "quiet", "after deferral no busy-loop waking")

        jit = cadence.jitter_seconds(c, "2026-12-25", 90)
        self.assertGreater(jit, 600)
        base = iso_ts("2026-12-25T08:00:00+08:00")
        conn = self.followups_conn()
        rev = conn.execute("SELECT revisit_at FROM followups WHERE id=?", (c,)).fetchone()[0]
        defers = [json.loads(x[0]) for x in conn.execute("SELECT detail FROM events WHERE kind='budget_defer'").fetchall()]
        conn.close()
        self.assertAlmostEqual(rev, base + jit, delta=1)
        self.assertIn({"ids": [c], "reason": "daily_budget"}, defers)

        # 次日 08:00 桶：尚未到 08:00+jitter -> quiet；实际首次可发时刻是 08:00+jitter 向上取整到 15 分钟 tick，不是 08:00 准点
        exp_tick = base + math.ceil(jit / 900.0) * 900
        self.assertGreater(exp_tick, base)
        first_work = None
        tick = base
        while tick <= base + 2 * 3600:
            os.environ["AUTONOMY_NOW"] = repr(tick)
            w = wake_line(tick)
            if tick < exp_tick:
                self.assertEqual(w, "quiet", dt.datetime.fromtimestamp(tick, TZ))
            else:
                self.assertTrue(w.startswith("work "), (tick, w))
                first_work = tick
                break
            tick += 900
        self.assertEqual(first_work, exp_tick)
        d2 = self._digest(first_work)
        self.assertEqual(d2["due_count"], 1)
        conn = self.followups_conn()
        try:
            r = sender.send_items(conn, board.load_settings(), str(c), "第三条", now=first_work)
        finally:
            conn.close()
        self.assertTrue(r["ok"], r)
        self.assertNotEqual(dt.datetime.fromtimestamp(first_work, TZ).strftime("%H:%M"), "08:00")

    def test_daily_chat_max_zero_cycles_one_wake_per_day_expires_and_no_flood(self):
        self.update_settings(daily_chat_max=0, chat_jitter_minutes=0, chat_min_gap_minutes=0, cooldown_minutes=0,
                             chat_ping=False, reminder_echo=False, outing=False, mood=False)
        a = self.add_via_apply(why="care", contract="echo", subject="零预算甲", revisit_at="now")
        c = self.add_via_apply(why="care", contract="echo", subject="零预算丙", revisit_at="now")
        d = self.add_via_apply(why="care", contract="echo", subject="零预算丁", revisit_at="now")
        b = self.add_via_apply(why="curiosity", contract="notice", subject="即将过期", revisit_at="now", expires_at="+1h")
        self.assertTrue(self.wake_line_at(self.t0).startswith("work "))
        self._digest(self.t0)
        self.assertEqual(self.wake_line_at(self.t0), "quiet")
        conn = self.followups_conn()
        revs = {i: conn.execute("SELECT revisit_at FROM followups WHERE id=?", (i,)).fetchone()[0] for i in (a, c, d, b)}
        conn.close()
        base2 = iso_ts("2026-12-25T08:00:00+08:00")
        for i, fid in enumerate((a, c, d, b)):
            self.assertAlmostEqual(revs[fid], base2 + cadence.jitter_seconds(fid, "2026-12-25", 90), delta=1)
        self.assertEqual(len({round(revs[i] - base2) for i in (a, c, d)}), 3, "different charged items must get distinct jitters")
        self.assertTrue(all(0 < revs[i] - base2 <= 5400 for i in (a, c, d)))

        # 第 2 天：08:00 一到先因过期条目的 expire 材料醒一次（digest cleanup 关掉它），其余等各自 revisit
        t = base2
        works_day2 = []
        while t < base2 + DAY:
            os.environ["AUTONOMY_NOW"] = repr(t)
            w = wake_line(t)
            if w.startswith("work "):
                works_day2.append(t)
                dd = self._digest(t)
                self.assertEqual(dd["due_count"], 0)
                self.assertEqual(wake_line(t), "quiet", "digest 处理完不应余留空醒材料")
            t += 900
        conn = self.followups_conn()
        rb = conn.execute("SELECT status, outcome FROM followups WHERE id=?", (b,)).fetchone()
        conn.close()
        self.assertEqual((rb["status"], rb["outcome"]), ("closed", "expired"))
        work_minutes = [dt.datetime.fromtimestamp(x, TZ).strftime("%H:%M") for x in works_day2]
        # 08:00 只处理过期；到点 08:00+jitter 的 a（约 08:45）以及 c/d（约 09:30）各一次；
        # 检查任意 08:00+jitter 之前没有提前空醒，且不会在同一 revisit 反复叫醒
        self.assertIn("08:00", work_minutes)
        self.assertTrue(all(m >= "08:00" for m in work_minutes))
        self.assertLessEqual(len(works_day2), 5, work_minutes)

        # 第 3 天用户把 daily_chat_max 改成 2：条目仍是各自 08:00+jitter 的 revisit，不会定在 08:00 准点一起涌出
        self.update_settings(daily_chat_max=2)
        base3 = iso_ts("2026-12-26T08:00:00+08:00")
        t = base3
        first_work = None
        while t < base3 + 3 * 3600:
            os.environ["AUTONOMY_NOW"] = repr(t)
            if wake_line(t).startswith("work "):
                first_work = t
                break
            t += 900
        self.assertIsNotNone(first_work)
        self.assertGreater(first_work, base3, "转成 max=2 后也不应在 08:00 准点发送")
        conn = self.followups_conn()
        rev3 = sorted(r[0] for r in conn.execute("SELECT revisit_at FROM followups WHERE status='active' AND why='care'").fetchall())
        conn.close()
        self.assertTrue(any(abs(r - first_work) < 1 for r in rev3) or first_work >= base3 + 900)

    def test_apply_jitter_rules_now_exempt_update_and_silent(self):
        self.update_settings(chat_jitter_minutes=45, chat_min_gap_minutes=0, cooldown_minutes=0,
                             daily_chat_max=2, chat_ping=False, reminder_echo=False, outing=False, mood=False)
        now = self.t0
        sh = self.add_via_apply(why="share", contract="notice", subject="分享now", revisit_at="now")
        cu = self.add_via_apply(why="curiosity", contract="notice", subject="好奇now", revisit_at="now")
        ca = self.add_via_apply(why="care", contract="echo", subject="关心now", revisit_at="now")
        future = self.add_via_apply(why="care", contract="echo", subject="未来1h", key="k-future", revisit_at="1h")
        util = self.add_via_apply(why="utility", contract="notice", subject="正事1h", revisit_at="1h")
        fire_id = self.inproc_apply({"add": [{"why": "care", "contract": "echo", "subject": "火now", "revisit_at": "now", "fire_id": "fa-qa"}]})["applied"]["added"][0]
        fire_id2 = self.inproc_apply({"add": [{"why": "care", "contract": "echo", "subject": "火1h", "revisit_at": "1h", "fire_id": "fb-qa"}]})["applied"]["added"][0]
        out = self.add_via_apply(why="share", contract="notice", subject="出门1h", key="o-key", revisit_at="1h",
                                 origin="outing", share_kind="news")

        conn = self.followups_conn()
        row = lambda i: conn.execute("SELECT why, contract, revisit_at, expires_at, origin, share_kind FROM followups WHERE id=?", (i,)).fetchone()
        dstr = "2026-12-24"
        self.assertEqual(row(sh)["revisit_at"], now)
        self.assertEqual(row(cu)["revisit_at"], now)
        self.assertEqual(row(ca)["revisit_at"], now)
        self.assertAlmostEqual(row(sh)["expires_at"], now + 2 * DAY, delta=1)
        self.assertAlmostEqual(row(cu)["expires_at"], now + 3 * DAY, delta=1)
        self.assertAlmostEqual(row(ca)["expires_at"], now + 7 * DAY, delta=1)
        self.assertAlmostEqual(row(future)["revisit_at"], now + 3600 + cadence.jitter_seconds("k-future", dstr, 45), delta=1)
        self.assertEqual(row(util)["revisit_at"], now + 3600)
        self.assertEqual(row(fire_id)["revisit_at"], now)
        self.assertEqual(row(fire_id2)["revisit_at"], now + 3600)
        self.assertAlmostEqual(row(out)["revisit_at"], now + 3600 + cadence.jitter_seconds("o-key", dstr, 45), delta=1)
        self.assertEqual((row(out)["origin"], row(out)["share_kind"], row(out)["contract"]), ("outing", "news", "notice"))

        def resc(i, payload):
            res = self.inproc_apply({"decisions": [dict(payload, id=i)]})
            self.assertTrue(res["ok"], res)
            return row(i)
        # silent next now：立即到期不抖动；silent 无 next：4h+jitter；update 无改动：绝不偷改时间
        self.assertEqual(resc(ca, {"action": "silent", "next": "now"})["revisit_at"], now)
        self.assertAlmostEqual(resc(ca, {"action": "silent", "next": "1h"})["revisit_at"],
                               now + 3600 + cadence.jitter_seconds(ca, dstr, 45), delta=1)
        before = row(ca)["revisit_at"]
        r_noop = self.inproc_apply({"decisions": [{"id": ca, "action": "update"}]})
        self.assertIn(ca, r_noop["applied"]["updated"])
        self.assertEqual(row(ca)["revisit_at"], before, "update with no meta/next must not reschedule")
        # update 只改分类不改时间（不加抖动）
        r_meta = resc(ca, {"action": "update", "contract": "notice"})
        self.assertEqual((r_meta["contract"], r_meta["revisit_at"]), ("notice", before))
        # update next：加抖动；改成 utility + next：豁免不加抖动
        self.assertAlmostEqual(resc(ca, {"action": "update", "next": "2h"})["revisit_at"],
                               now + 7200 + cadence.jitter_seconds(ca, dstr, 45), delta=1)
        self.assertEqual(resc(ca, {"action": "update", "why": "utility", "next": "1h"})["revisit_at"], now + 3600)
        # silent 无 next：4h（notice 也是 4h 由 action=silent 强制）+ 抖动
        self.assertAlmostEqual(resc(cu, {"action": "silent"})["revisit_at"],
                               now + 4 * 3600 + cadence.jitter_seconds(cu, dstr, 45), delta=1)
        # changed_meta 与 next 同时传入：改分类到 share 强制 notice，并按新类排期加抖动
        r_combo = resc(future, {"action": "silent", "next": "4h", "why": "share", "contract": "echo"})
        self.assertEqual((r_combo["why"], r_combo["contract"]), ("share", "notice"))
        self.assertAlmostEqual(r_combo["revisit_at"], now + 4 * 3600 + cadence.jitter_seconds(future, dstr, 45), delta=1)
        # 豁免正事 silent/update 改期不加抖动
        util2 = self.add_via_apply(why="utility", contract="notice", subject="正事无抖动2", revisit_at="2h")
        self.assertEqual(resc(util2, {"action": "silent", "next": "1h"})["revisit_at"], now + 3600)
        self.assertEqual(resc(util2, {"action": "update", "next": "2h"})["revisit_at"], now + 7200)
        conn.close()

    def test_mixed_batch_exempt_and_charged(self):
        self.update_settings(chat_jitter_minutes=0, chat_min_gap_minutes=0, cooldown_minutes=0,
                             daily_chat_max=1, share_daily_max=2, chat_ping=False, reminder_echo=False,
                             outing=False, mood=False)
        u1 = self.add_via_apply(why="utility", contract="notice", subject="正事1", revisit_at="now")
        c1 = self.add_via_apply(why="care", contract="echo", subject="非正事1", revisit_at="now")
        r = self.inproc_send(f"{u1},{c1}", "混搭批次")
        self.assertTrue(r["ok"], r)
        conn = self.followups_conn()
        det = json.loads(conn.execute("SELECT detail FROM events WHERE kind='send' ORDER BY id DESC LIMIT 1").fetchone()[0])
        self.assertIs(det["charged"], True)
        self.assertEqual(sorted(det["whys"]), ["care", "utility"])
        self.assertEqual(cadence.charged_sends_today(conn, board.load_settings(), self.t0), 1)

        u2 = self.add_via_apply(why="utility", contract="notice", subject="正事2", revisit_at="now")
        cr = self.inproc_apply({"add": [{"why": "care", "contract": "echo", "subject": "cron回音", "revisit_at": "now", "fire_id": "f-mix"}]})["applied"]["added"][0]
        self.assertTrue(self.inproc_send(u2, "正事照发")["ok"])
        self.assertTrue(self.inproc_send(cr, "cron回音照发")["ok"])
        dets = [json.loads(x[0]) for x in conn.execute("SELECT detail FROM events WHERE kind='send' ORDER BY id").fetchall()]
        self.assertIs(dets[1]["charged"], False)
        self.assertIs(dets[2]["charged"], False)

        u3 = self.add_via_apply(why="utility", contract="notice", subject="正事3", revisit_at="now")
        u4 = self.add_via_apply(why="utility", contract="notice", subject="正事4", revisit_at="now")
        self.assertTrue(self.inproc_send(f"{u3},{u4}", "全豁免批次")["ok"])
        det_last = json.loads(conn.execute("SELECT detail FROM events WHERE kind='send' ORDER BY id DESC LIMIT 1").fetchone()[0])
        self.assertIs(det_last["charged"], False)
        self.assertEqual(cadence.charged_sends_today(conn, board.load_settings(), self.t0), 1)

        c9 = self.add_via_apply(why="care", contract="echo", subject="超限", revisit_at="now")
        r9 = self.inproc_send(c9, "应该被预算拒绝")
        self.assertEqual((r9["ok"], r9["refused"], r9["error"]), (False, "daily_budget", "blocked by daily_budget"))
        self.assertEqual(len(self.bot_deliver_calls()), 4)
        conn.close()

    def test_share_daily_max_weekly_caps_with_budget_zero_and_rolling_release(self):
        self.update_settings(chat_jitter_minutes=0, chat_min_gap_minutes=0, cooldown_minutes=0,
                             daily_chat_max=2, share_daily_max=1, share_weekly_caps={"repo": 1, "video": 2},
                             chat_ping=False, reminder_echo=False, outing=False, mood=False)
        s1 = self.add_via_apply(why="share", contract="notice", subject="新闻分享1", revisit_at="now", share_kind="news")
        s2 = self.add_via_apply(why="share", contract="notice", subject="新闻分享2", revisit_at="now", share_kind="news")
        self.assertTrue(self.inproc_send(s1, "分享一条")["ok"])
        r2 = self.inproc_send(s2, "分享二条")
        self.assertEqual((r2["ok"], r2["refused"]), (False, "share_daily_cap"))
        self.assertEqual(cadence.charged_sends_today(self.followups_conn(), board.load_settings(), self.t0), 1)

        # 周上限独立于每日预算：daily_chat_max=0 时 repo 周上限仍然生效，utility/cron exempt 仍能发
        self.update_settings(daily_chat_max=0, share_weekly_caps={"repo": 1, "video": 2}, share_daily_max=2)
        repo1 = self.add_via_apply(why="share", contract="notice", subject="仓库1", revisit_at="now", share_kind="repo")
        res2 = self.inproc_apply({"add": [{"why": "share", "contract": "notice", "subject": "仓库2",
                                           "revisit_at": "now", "share_kind": "repo"}]})
        self.assertEqual(res2["applied"]["added"], [])
        self.assertEqual(res2["skipped"], [{"where": "add", "index": 0, "reason": "weekly_cap", "kind": "repo"}])
        self.assertEqual(self.inproc_send(repo1, "仓库分享")["refused"], "daily_budget")
        v1 = self.add_via_apply(why="share", contract="notice", subject="视频1", revisit_at="now", share_kind="video")
        v2 = self.add_via_apply(why="share", contract="notice", subject="视频2", revisit_at="now", share_kind="video")
        self.assertGreater(v1, 0)
        rv3 = self.inproc_apply({"add": [{"why": "share", "contract": "notice", "subject": "视频3",
                                          "revisit_at": "now", "share_kind": "video"}]})
        self.assertEqual(rv3["skipped"], [{"where": "add", "index": 0, "reason": "weekly_cap", "kind": "video"}])
        # 上面确认 repo 满后 add 被拒、不产生 side effect（不会被插入）
        conn = self.followups_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM followups WHERE subject LIKE '仓库%'").fetchone()[0], 1)
        util = self.add_via_apply(why="utility", contract="notice", subject="预算零仍发正事", revisit_at="now")
        self.assertTrue(self.inproc_send(util, "正事照发")["ok"])
        cr = self.inproc_apply({"add": [{"why": "care", "contract": "echo", "subject": "预算零cron回音", "revisit_at": "now", "fire_id": "f-zero"}]})["applied"]["added"][0]
        self.assertTrue(self.inproc_send(cr, "cron照发")["ok"])
        self.assertEqual(self.inproc_send(v1, "视频")["refused"], "daily_budget")

        # 7 天滚动释放：把 repo1 的 created_at 挪到 8 天前，repo 可再插入一条
        conn.execute("UPDATE followups SET created_at=? WHERE id=?", (self.t0 - 8 * DAY, repo1))
        conn.commit()
        conn.close()
        r_new = self.inproc_apply({"add": [{"why": "share", "contract": "notice", "subject": "仓库滚动后可加",
                                            "revisit_at": "+1d", "share_kind": "repo"}]})
        self.assertEqual(len(r_new["applied"]["added"]), 1, r_new)
        # news / other 不受 share_kind 周上限限制
        for i in range(3):
            r_n = self.inproc_apply({"add": [{"why": "share", "contract": "notice", "subject": f"other-{i}",
                                              "revisit_at": "+1d", "share_kind": "other"}]})
            self.assertEqual(len(r_n["applied"]["added"]), 1, r_n)

    def test_dirty_settings_values_tolerated(self):
        for raw, exp in (("5", 2), ("-3", 0), ("abc", 2), (True, 2), (False, 2), (None, 2), ([2], 2), (1.9, 1), ("1", 1)):
            self.assertEqual(board.int_setting({"daily_chat_max": raw}, "daily_chat_max", 2, 0, 2), exp, repr(raw))
        self.assertEqual(board.int_setting({"outing_pool_max": True}, "outing_pool_max", 6, 1, 10), 6)
        self.assertEqual(board.int_setting({"outing_pool_max": 0}, "outing_pool_max", 6, 1, 10), 1)
        self.assertEqual(board.interests_list({"interests": None}), board.DEFAULT_INTERESTS)
        self.assertEqual(board.interests_list({"interests": 123}), board.DEFAULT_INTERESTS)
        self.assertEqual(board.interests_list({"interests": {"a": 1}}), board.DEFAULT_INTERESTS)
        self.assertEqual(board.interests_list({"interests": [None, "", True, ["x"], {"y": 1}, " 天文 ", "天文", 7]}), ["天文", "7"])
        self.assertEqual(board.interests_list({"interests": "、, ，"}), board.DEFAULT_INTERESTS)
        self.assertEqual(applylane.weekly_caps({"share_weekly_caps": None}), {"repo": 1, "video": 2})
        self.assertEqual(applylane.weekly_caps({"share_weekly_caps": []}), {"repo": 1, "video": 2})
        self.assertEqual(applylane.weekly_caps({"share_weekly_caps": {}}), {"repo": 1, "video": 2})
        self.assertEqual(applylane.weekly_caps({"share_weekly_caps": "abc"}), {"repo": 1, "video": 2})
        self.assertEqual(applylane.weekly_caps({"share_weekly_caps": {"repo": True, "video": "2"}}), {"repo": 1, "video": 2})
        self.assertEqual(applylane.weekly_caps({"share_weekly_caps": {"repo": -3, "video": 1.9}}), {"repo": 0, "video": 1})
        self.assertEqual(applylane.weekly_caps({"share_weekly_caps": {"news": 4}}), {"repo": 1, "video": 2, "news": 4})

        # 脏值进 budget_state / gate / open_ping / held_reason 均不崩且按默认值处理
        conn = board.connect()
        try:
            dirty = {"timezone": "Asia/Shanghai", "daily_chat_max": True, "chat_min_gap_minutes": "abc",
                     "chat_jitter_minutes": [1], "share_daily_max": "abc", "outing_pool_max": True,
                     "interests": None, "share_weekly_caps": "abc", "chat_ping": True, "chat_ping_idle_hours": "abc"}
            st = cadence.budget_state(conn, dirty, self.t0)
            self.assertEqual((st["max"], st["min_gap_minutes"], st["used"], st["left"]), (2, 90.0, 0, 2))
            self.assertEqual(cadence.charge_gate(conn, dirty, self.t0), (True, None))
            cadence.open_ping_window(conn, dirty, self.t0, consume=False)
            held, reason = gates.held_reason(True, "share", None, {"share_daily_max": "abc"}, 1)
            self.assertEqual((held, reason), (False, None))
            held2, reason2 = gates.held_reason(True, "share", None, {"share_daily_max": True}, 1)
            self.assertEqual((held2, reason2), (False, None))
            wb = applylane.weekly_block(conn, dirty, self.t0)
            self.assertEqual((wb["repo_max"], wb["video_max"]), (1, 2))
        finally:
            conn.close()
        # 设置文件里 share_daily_max 脏值 + 发送 share 不崩（默认 2）
        self.update_settings(chat_jitter_minutes=0, chat_min_gap_minutes=0, cooldown_minutes=0,
                             daily_chat_max=2, share_daily_max=True, chat_ping=False, reminder_echo=False, outing=False, mood=False)
        ids = [self.add_via_apply(why="share", contract="notice", subject=f"脏配置分享{i}", revisit_at="now") for i in range(2)]
        for i in ids:
            self.assertTrue(self.inproc_send(i, "分享")["ok"])
        conn = self.followups_conn()
        self.assertEqual(cadence.budget_state(conn, dict(board.load_settings(), daily_chat_max="5"), self.t0)["max"], 2)
        conn.close()


class TestV12QaPingMoodWake(TestEnv):
    def test_charged_queued_fail_reverts_budget_and_clears_placeholder_receipt(self):
        self.update_settings(chat_jitter_minutes=0, chat_min_gap_minutes=0, cooldown_minutes=0,
                             daily_chat_max=2, chat_ping=False, reminder_echo=False, outing=False, mood=False)
        self.set_bot_mode("queued")
        fid = self.add_via_apply(why="care", contract="echo", subject="排队失败回滚", revisit_at="now")
        r = self.inproc_send(fid, "先排队")
        self.assertTrue(r.get("ok") and r.get("queued"), r)
        did = r["delivery_id"]
        conn = self.followups_conn()
        row = conn.execute("SELECT sends, sent_text, sent_msg_id, status FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual(row["sends"], 1)
        self.assertEqual(row["sent_text"], "（已递主会话，排队中）")
        self.assertTrue(str(row["sent_msg_id"]).startswith("botchat:"))
        self.assertEqual(cadence.budget_state(conn, board.load_settings(), self.t0)["used"], 1)
        conn.close()
        # 回执终态失败 -> 额度立即回补、占位回执字段清空
        self.set_receipt(did, {"status": "failed", "admission_id": "adm-qf", "error": "late fail"})
        self.inproc_digest(now=self.t0 + 60)
        conn = self.followups_conn()
        row2 = conn.execute("SELECT sends, sent_text, sent_msg_id, sent_at, last_sent_at, status FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual(row2["sends"], 0)
        self.assertEqual(row2["status"], "active")
        self.assertIsNone(row2["sent_text"])
        self.assertIsNone(row2["sent_msg_id"])
        self.assertIsNone(row2["sent_at"])
        self.assertIsNone(row2["last_sent_at"])
        st = cadence.budget_state(conn, board.load_settings(), self.t0 + 60)
        self.assertEqual((st["used"], st["left"]), (0, 2))
        rev = [json.loads(x[0]) for x in conn.execute("SELECT detail FROM events WHERE kind='send_reverted'").fetchall()]
        self.assertEqual(len(rev), 1)
        self.assertEqual(rev[0]["delivery_id"], did)
        conn.close()
        # 回补后当天可正常再发 charged
        self.set_now(self.t0 + 120)
        self.set_bot_mode("settled", reply="补发成功")
        self.assertTrue(self.inproc_send(fid, "再发一次")["ok"])
        self.assertEqual(cadence.budget_state(self.followups_conn(), board.load_settings(), self.t0 + 120)["used"], 1)

    def test_ambiguous_confirmed_charges_exactly_once_text_and_ping(self):
        self.update_settings(chat_jitter_minutes=0, chat_min_gap_minutes=0, cooldown_minutes=0,
                             daily_chat_max=2, chat_ping=True, reminder_echo=False, outing=False, mood=False)
        self.set_bot_mode("exception")
        fid = self.add_via_apply(why="care", contract="echo", subject="模糊递送文本", revisit_at="now")
        rt = self.inproc_send(fid, "异常但可能已递")
        self.assertFalse(rt["ok"])
        self.assertTrue(rt.get("ambiguous"))
        did_t = rt["delivery_id"]
        conn = self.followups_conn()
        try:
            rp = sender.send_ping(conn, board.load_settings(), "异常但可能已递的闲聊", self.t0)
        finally:
            conn.close()
        self.assertFalse(rp["ok"])
        self.assertTrue(rp.get("ambiguous"))
        did_p = rp["delivery_id"]
        conn = self.followups_conn()
        self.assertEqual(cadence.charged_sends_today(conn, board.load_settings(), self.t0), 0)
        conn.close()
        # 事后两端都确认 settled 且有真实回复 -> 各补记 1 条 charged send（仅一次）
        self.set_receipt(did_t, {"status": "settled", "admission_id": "at", "reply": "文本其实说出去了"})
        self.set_receipt(did_p, {"status": "settled", "admission_id": "ap", "reply": "闲聊其实也说出口了"})
        self.inproc_digest(now=self.t0 + 60)
        conn = self.followups_conn()
        evs = [json.loads(x[0]) for x in conn.execute("SELECT detail FROM events WHERE kind='send'").fetchall()]
        self.assertEqual(len(evs), 2, evs)
        self.assertEqual({e["delivery_id"] for e in evs}, {did_t, did_p})
        self.assertTrue(all(e.get("charged") is True and e.get("reconciled") is True for e in evs))
        self.assertEqual(sum(1 for e in evs if e.get("ping") is True), 1)
        row = conn.execute("SELECT sends, sent_text, status FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual((row["sends"], row["sent_text"], row["status"]), (1, "文本其实说出去了", "active"))
        self.assertEqual(cadence.charged_sends_today(conn, board.load_settings(), self.t0 + 60), 2)
        conn.close()
        # 再次 digest 不重复扣费
        self.inproc_digest(now=self.t0 + 3600)
        conn = self.followups_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE kind='send'").fetchone()[0], 2)
        self.assertEqual(cadence.charged_sends_today(conn, board.load_settings(), self.t0 + 3600), 2)
        conn.close()

    def test_outings_batch_eviction_and_capped_add_no_side_effect(self):
        self.update_settings(outing_pool_max=2, chat_jitter_minutes=0, chat_min_gap_minutes=0, cooldown_minutes=0,
                             daily_chat_max=2, share_weekly_caps={"repo": 1, "video": 2},
                             chat_ping=False, reminder_echo=False, outing=False, mood=False)
        res = self.inproc_apply({"add": [
            {"why": "share", "contract": "notice", "origin": "outing", "share_kind": "news", "subject": f"出门{i}", "revisit_at": "+1d"}
            for i in range(4)]})
        self.assertTrue(res["ok"], res)
        added = res["applied"]["added"]
        self.assertEqual(len(added), 4)
        self.assertEqual(res["applied"]["evicted"], added[:2])
        conn = self.followups_conn()
        statuses = {r["id"]: (r["status"], r["outcome"]) for r in conn.execute("SELECT id, status, outcome FROM followups").fetchall()}
        self.assertEqual(statuses[added[0]], ("closed", "evicted"))
        self.assertEqual(statuses[added[1]], ("closed", "evicted"))
        self.assertEqual(statuses[added[2]], ("active", None))
        self.assertEqual(statuses[added[3]], ("active", None))
        evs = [json.loads(x[0]) for x in conn.execute("SELECT detail FROM events WHERE kind='evict' ORDER BY id").fetchall()]
        self.assertEqual(evs, [{"ids": [added[0]], "new_subject": "出门2"},
                               {"ids": [added[1]], "new_subject": "出门3"}])
        conn.close()
        # 被 weekly_cap 拒绝的 outing add 不得触发淘汰/改变池子
        r1 = self.inproc_apply({"add": [{"why": "share", "contract": "notice", "origin": "outing",
                                         "share_kind": "repo", "subject": "仓库出门1", "revisit_at": "+1d"}]})
        self.assertEqual(len(r1["applied"]["added"]), 1, r1)
        active_before = {r[0] for r in self.followups_conn().execute("SELECT id FROM followups WHERE status='active' AND origin='outing'").fetchall()}
        r2 = self.inproc_apply({"add": [{"why": "share", "contract": "notice", "origin": "outing",
                                         "share_kind": "repo", "subject": "仓库出门2（周上限拒绝）", "revisit_at": "+1d"}]})
        self.assertEqual(r2["applied"]["added"], [])
        self.assertEqual(r2["applied"]["evicted"], [])
        self.assertEqual(r2["skipped"], [{"where": "add", "index": 0, "reason": "weekly_cap", "kind": "repo"}])
        conn = self.followups_conn()
        active_after = {r[0] for r in conn.execute("SELECT id FROM followups WHERE status='active' AND origin='outing'").fetchall()}
        self.assertEqual(active_after, active_before)
        self.assertLessEqual(len(active_after), 2)
        conn.close()

    def test_ping_cli_edges_no_window_forced_call_charges(self):
        self.update_settings(chat_jitter_minutes=0, chat_min_gap_minutes=0, cooldown_minutes=0,
                             daily_chat_max=2, chat_ping=True, reminder_echo=False, outing=False, mood=False)
        p_bad = self.run_cli("send", "--ping", "--ids", "", "--text", "带空ids也算同时给")
        self.assertEqual(p_bad.returncode, 2)
        self.assertEqual(json.loads(p_bad.stdout)["error"], "invalid args: --ping takes no --ids")
        p_empty = self.run_cli("send", "--ping", "--text", "  ")
        self.assertEqual(p_empty.returncode, 1)
        # chat_ping=True 但不在窗口时强行调用不崩；系统不硬拦窗口（prompt 限制），照常扣 charged 预算
        self.set_bot_mode("settled", reply="刚忙完，你咋样")
        r1 = self.run_json("send", "--ping", "--text", "不在窗口强行闲聊一")
        self.assertTrue(r1["ok"] and r1["ping"], r1)
        r2 = self.run_json("send", "--ping", "--text", "不在窗口强行闲聊二")
        self.assertTrue(r2["ok"], r2)
        r3 = self.run_json("send", "--ping", "--text", "第三条应被预算拦", check=False)
        self.assertEqual((r3["ok"], r3["refused"]), (False, "daily_budget"))
        conn = self.followups_conn()
        evs = [json.loads(x[0]) for x in conn.execute("SELECT detail FROM events WHERE kind='send'").fetchall()]
        self.assertEqual([(e.get("ping"), e.get("charged")) for e in evs], [(True, True), (True, True)])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM followups").fetchone()[0], 0)
        self.assertEqual(cadence.charged_sends_today(conn, board.load_settings(), self.t0), 2)
        conn.close()

        # 没给 --text 且空 stdin -> 不崩、不扣费
        self.set_now(self.t0 + DAY)
        p_no = self.run_cli("send", "--ping", input_text="")
        self.assertEqual(p_no.returncode, 1)
        self.assertFalse(json.loads(p_no.stdout)["ok"])

    def test_ping_noise_prefix_and_compose_ping_no_real_names(self):
        self.update_settings(outing_salt="v12-ping-salt", chat_ping=True, chat_min_gap_minutes=0,
                             chat_jitter_minutes=0, cooldown_minutes=0, reminder_echo=False, outing=False, mood=False)
        s = board.load_settings()
        ds = None
        for i in range(30):
            dsx = (dt.date(2026, 12, 25) + dt.timedelta(days=i)).isoformat()
            if cadence.ping_day_plan(dsx, s):
                ds = dsx
                break
        wid, wts = cadence.ping_day_plan(ds, s)[0]
        now = wts + 60
        self.set_now(now)
        self.add_chat("刚聊过一句", now - 5 * 3600, source="weixin", user_id="wx-ping", sid="s-ping-noise")
        self.add_chat("[后台留意递话 · 纯闲聊，不是主人发来的]\n随口搭句话", now - 60, source="weixin", user_id="wx-ping", sid="s-ping-noise")
        self.assertEqual(intake.last_owner_message_ts(s, now), now - 5 * 3600)
        conn = board.connect()
        try:
            self.assertIsNone(cadence.open_ping_window(conn, dict(s, chat_ping_idle_hours="abc"), now, consume=False))
            self.assertIsNone(cadence.open_ping_window(conn, dict(s, chat_ping_idle_hours=True), now, consume=False))
            # 删除真实主人消息后（只剩噪声前缀），idle 以 0 计，窗口可开
            sc = sqlite3.connect(str(self.db_file))
            sc.execute("DELETE FROM messages WHERE content LIKE '%刚聊过一句%'")
            sc.commit()
            sc.close()
        finally:
            conn.close()
        self.assertEqual(intake.last_owner_message_ts(s, now), 0.0)
        self.assertEqual(intake.owner_messages_between(s, now - 3600, now, limit=10), [])
        conn = board.connect()
        try:
            self.assertEqual(cadence.open_ping_window(conn, dict(s, chat_ping_idle_hours="abc"), now, consume=False), wid)
        finally:
            conn.close()

        msg = mainlane.compose_ping("刚想到个事", {"band": "normal", "tone_hint": "不该出现"}, "评测对象")
        self.assertTrue(msg.startswith("[后台留意递话 · 纯闲聊，不是评测对象发来的]"))
        self.assertIn("评测对象", msg)
        self.assertNotIn("主人", msg)
        self.assertNotIn("心情提示", msg)
        self.assertNotIn("不该出现", msg)
        low = mainlane.compose_ping("随口一句", {"band": "low", "tone_hint": "有点蔫：短一点"}, "评测对象")
        self.assertIn("心情提示：有点蔫", low)
        self.assertIn("[SILENT]", low)
        self.assertIn("别像打卡", low)
        plain = mainlane.compose_ping("随口一句")
        self.assertIn("不是主人发来的", plain)
        self.assertNotIn("心情提示", plain)

    def test_mood_replied_fn_real_semantics_and_low_priority(self):
        self.update_settings(mood=True, reminder_echo=False, outing=False, chat_ping=False,
                             chat_min_gap_minutes=0, chat_jitter_minutes=0, cooldown_minutes=0)
        conn = board.connect()
        settings = board.load_settings()
        try:
            v0 = mood.evaluate(conn, settings, self.t0, replied_fn=lambda a, b: True)
            self.assertEqual(v0["state"], "normal")
            conn.commit()
            board.log_event(conn, "send", {"ids": [1], "charged": True}, self.t0 + 3600)
            conn.commit()
            # 提供 replied_fn 时必须真的使用它判 good（而非仅看 close accepted）
            v_good = mood.evaluate(conn, settings, self.t0 + 13 * 3600, replied_fn=lambda a, b: True)
            self.assertEqual((v_good["state"], v_good["band"]), ("good", "high"))
            # replied_fn 参数窗口语义：send 后 4h 内的窗口才应命中（这里只验证接口被真实调用）
            seen_windows = []
            v_check = mood.evaluate(conn, settings, self.t0 + 13 * 3600,
                                    replied_fn=lambda a, b: seen_windows.append((a, b)) or False)
            self.assertEqual(v_check["state"], "good", "12h 最短停留内已切 good 后不会立刻回落")
            self.assertTrue(seen_windows)
            self.assertEqual(seen_windows[0], (self.t0 + 3600, self.t0 + 3600 + 4 * 3600))
        finally:
            conn.close()

        # replied_fn=False 时忽略 accepted close 兜底；去掉 replied_fn 才用 close 兜底
        self.tearDown()
        self.setUp()
        self.update_settings(mood=True, reminder_echo=False, outing=False, chat_ping=False,
                             chat_min_gap_minutes=0, chat_jitter_minutes=0, cooldown_minutes=0)
        conn = board.connect()
        settings = board.load_settings()
        try:
            mood.evaluate(conn, settings, self.t0)
            board.log_event(conn, "close", {"id": 1, "outcome": "accepted"}, self.t0 + 100)
            conn.commit()
            v_false = mood.evaluate(conn, settings, self.t0 + 13 * 3600, replied_fn=lambda a, b: False)
            self.assertEqual(v_false["state"], "normal")
            v_plain = mood.evaluate(conn, settings, self.t0 + 13 * 3600 + 10)
            self.assertEqual(v_plain["state"], "good")
        finally:
            conn.close()

        # annoyed 与 replied_fn 的 good 同时存在 -> low 优先（首次评估直接 low）
        self.tearDown()
        self.setUp()
        self.update_settings(mood=True, reminder_echo=False, outing=False, chat_ping=False,
                             chat_min_gap_minutes=0, chat_jitter_minutes=0, cooldown_minutes=0)
        conn = board.connect()
        try:
            board.log_event(conn, "send", {"ids": [1], "charged": True}, self.t0 - 100)
            board.log_event(conn, "close", {"id": 1, "outcome": "annoyed"}, self.t0 - 50)
            conn.commit()
            v_low = mood.evaluate(conn, board.load_settings(), self.t0, replied_fn=lambda a, b: True)
            self.assertEqual(v_low["state"], "low")
            self.assertTrue(any("有点蔫" in c for c in [v_low["tone_hint"]]))
        finally:
            conn.close()

    def test_mood_digest_prefetches_owner_messages_once_for_many_sends(self):
        self.update_settings(mood=True, reminder_echo=False, outing=False, chat_ping=False,
                             chat_min_gap_minutes=0, chat_jitter_minutes=0, cooldown_minutes=0)
        self.inproc_digest(now=self.t0)  # 首次存 normal since t0
        conn = board.connect()
        try:
            for i in range(10):
                board.log_event(conn, "send", {"ids": [i + 1], "charged": True}, self.t0 + 3600 + i * 30)
            conn.commit()
        finally:
            conn.close()
        calls = []

        def fake_between(settings, start, end, limit=5):
            calls.append((start, end, limit))
            return [{"t": "", "ts": self.t0 + 4200, "src": "weixin", "text": "回你一句"}]
        with mock.patch.object(review, "owner_messages_between", side_effect=fake_between):
            d = self.inproc_digest(now=self.t0 + 13 * 3600)
        self.assertEqual(len(calls), 1, "10 条 send 不应触发 10 次 state.db 查询")
        self.assertEqual(calls[0][2], 1000000)
        self.assertAlmostEqual(calls[0][0], self.t0 + 13 * 3600 - 24 * 3600 - 1, delta=1)
        self.assertEqual((d["mood"]["state"], d["mood"]["band"]), ("good", "high"))

    def test_wake_readonly_across_states_and_bad_inputs(self):
        self.update_settings(mood=True, outing=True, outing_salt="rhythm-qa", chat_ping=True,
                             daily_chat_max=2, chat_min_gap_minutes=90, cooldown_minutes=0, reminder_echo=True)
        # 构造丰富状态：豁免 due、charged due、预算用掉 2 条、mood 状态、notes、out_come
        u = self.add_via_apply(why="utility", contract="notice", subject="正事到期", revisit_at="now")
        c = self.add_via_apply(why="care", contract="echo", subject="非正事到期", revisit_at="now")
        self.assertTrue(u > 0 and c > 0)
        conn = board.connect()
        try:
            for i in range(2):
                board.log_event(conn, "send", {"ids": [100 + i], "charged": True, "delivery_id": f"{i}" * 32}, self.t0 - 60)
            board.kv_set(conn, "last_send", repr(self.t0 - 30))
            conn.commit()
        finally:
            conn.close()
        db_file = board.db_path()

        def check_ro(ts):
            before = hashlib.sha256(db_file.read_bytes()).hexdigest()
            out = wake_line(ts)
            after = hashlib.sha256(db_file.read_bytes()).hexdigest()
            self.assertEqual(before, after, f"wake must be 100% readonly at {ts}")
            return out

        t_ping = iso_ts("2026-12-22T11:15:30+08:00")
        samples = [self.t0, self.t0 + 60, iso_ts("2026-12-24T23:30:00+08:00"), iso_ts("2026-12-25T03:00:00+08:00"),
                   t_ping, iso_ts("2026-12-21T09:45:30+08:00"), iso_ts("2026-12-21T20:30:30+08:00")]
        outs = []
        for ts in samples:
            outs.append(check_ro(ts))
        self.assertEqual(outs[2], "quiet")
        self.assertEqual(outs[3], "quiet")
        # 静默状态下同样只读且 quiet
        conn = board.connect()
        try:
            board.set_silence(conn, self.t0 + 3600, "测试静默", "owner")
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(check_ro(self.t0 + 10), "quiet")
        conn = board.connect()
        try:
            board.set_silence(conn, 0, "", "model")
            conn.commit()
        finally:
            conn.close()

        # 坏 kv JSON / 坏 settings / 缺 state.db / 坏 followups.db
        conn = board.connect()
        try:
            for k, v in (("consumed_pings", "{bad"), ("consumed_windows", "[1,2"), ("pending_receipts", "oops"),
                         ("mood_state", "{bad"), ("offered_due_ids", "nope"), ("offered_cron_map", "[]"),
                         ("last_send", "not-a-number")):
                board.kv_set(conn, k, v)
            conn.commit()
        finally:
            conn.close()
        check_ro(self.t0 + 120)
        sp = board.settings_path()
        orig = sp.read_text(encoding="utf-8")
        sp.write_text("{broken json", encoding="utf-8")
        try:
            out = wake_line(self.t0 + 180)
            self.assertIsInstance(out, str)
        finally:
            sp.write_text(orig, encoding="utf-8")
        self.update_settings(timezone=["bad-tz"], quiet_hours=123, capture_interval_minutes="abc",
                             daily_chat_max=True, chat_ping_idle_hours="abc", interests=123, share_weekly_caps="x")
        out = wake_line(self.t0 + 240)
        self.assertIsInstance(out, str)
        self.assertTrue(out == "quiet" or out.startswith("work "), out)

        self.db_file.unlink()  # 缺 state.db：last_owner_message_ts 返回 0 不崩
        self.assertEqual(intake.last_owner_message_ts(board.load_settings(), self.t0), 0.0)
        self.assertIsInstance(wake_line(self.t0 + 300), str)
        conn = board.connect()
        try:
            cadence.open_ping_window(conn, board.load_settings(), self.t0 + 400, consume=False)
            mainlane._revert_items(conn, [], self.t0)
        finally:
            conn.close()

        broken_dir = self.tmp / "broken_data"
        broken_dir.mkdir()
        (broken_dir / "followups.db").write_bytes(b"this is definitely not sqlite")
        old_data = os.environ.get("AUTONOMY_DATA_DIR")
        os.environ["AUTONOMY_DATA_DIR"] = str(broken_dir)
        try:
            self.assertEqual(wake_line(self.t0 + 360), "quiet")
        finally:
            if old_data is None:
                os.environ.pop("AUTONOMY_DATA_DIR", None)
            else:
                os.environ["AUTONOMY_DATA_DIR"] = old_data


class TestV12QaDocsAndCLI(TestEnv):
    def _run_shlex(self, cmd_str, input_text=None):
        toks = shlex.split(cmd_str, posix=True)
        if toks and toks[0] in ("python3", "python"):
            toks = [sys.executable] + toks[1:]
        return subprocess.run(toks, input=input_text, capture_output=True, text=True, encoding="utf-8",
                              timeout=60, env=os.environ.copy(), cwd=str(ROOT))

    def test_usage_and_prompt_examples_execute_with_real_cli(self):
        self.update_settings(chat_jitter_minutes=0, chat_min_gap_minutes=0, cooldown_minutes=0,
                             daily_chat_max=2, share_daily_max=2, share_weekly_caps={"repo": 1, "video": 2},
                             chat_ping=True, reminder_echo=False, outing=False, mood=False)
        self.set_bot_mode("settled", reply="行，我记下了，回头顺嘴问一句")
        conn = self.followups_conn()
        conn.execute("INSERT INTO followups (id,key,why,contract,subject,revisit_at,status,created_at,expires_at,sends,source,origin) "
                     "VALUES (80,'qa-80','utility','notice','正事提醒80',?, 'active', ?, ?, 0,'chat','chat')",
                     (self.t0, self.t0, self.t0 + 7 * DAY))
        conn.commit()
        conn.close()
        d = self.inproc_digest()
        u = d["usage"]
        # send_example 原样执行
        p = self._run_shlex(u["send_example"])
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        out = json.loads(p.stdout)
        self.assertTrue(out["ok"], out)
        self.assertIn("维生素", self.bot_deliver_calls()[-1]["message"])
        # ping_example（去掉说明性中文括注）原样执行
        ping_cmd = re.match(r'^(.*send --ping --text "[^"]*")', u["ping_example"]).group(1)
        p = self._run_shlex(ping_cmd)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        out_p = json.loads(p.stdout)
        self.assertTrue(out_p["ok"] and out_p["ping"], out_p)
        self.assertIn("纯闲聊", self.bot_deliver_calls()[-1]["message"])
        self.assertIn("好久没聊了", self.bot_deliver_calls()[-1]["message"])
        # apply_example 里的 JSON 通过真实 CLI apply 执行
        ap_json = re.search(r"echo '(\{.*?\})' \|", u["apply_example"]).group(1)
        p_apply = self.run_cli("apply", input_text=ap_json)
        self.assertEqual(p_apply.returncode, 0, p_apply.stderr)
        self.assertTrue(json.loads(p_apply.stdout)["ok"])
        # silence_example 原样执行并恢复
        p = self._run_shlex(u["silence_example"])
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("silenced", p.stdout)
        self.assertEqual(self.run_cli("silence", "--owner-resume").returncode, 0)
        # usage 模板字段与 apply 接受的字段一致（无 mood 填参）
        tpl = u["apply_template"]
        self.assertNotIn("mood", tpl)
        self.assertTrue({"decisions", "add", "notes"} <= set(tpl))
        self.assertTrue({"origin", "share_kind", "contract", "why", "revisit_at", "fire_id"} <= set(tpl["add"][0]))

        # prompts/review.md 中真实命令示例：把占位路径替换成真实路径执行
        conn = self.followups_conn()
        conn.execute("UPDATE followups SET status='active', outcome=NULL, sends=0, sent_at=NULL, last_sent_at=NULL, "
                     "sent_msg_id=NULL, sent_text=NULL, revisit_at=? WHERE id=80", (self.t0,))
        conn.commit()
        conn.close()
        prompt = (ROOT / "prompts" / "review.md").read_text(encoding="utf-8")
        m = re.search(r'python3 "[^"]*followups\.py" send --ids 80 --next 4h --text "[^"]+"', prompt)
        self.assertIsNotNone(m, "prompt send example missing")
        cmd = m.group(0)
        exe = sys.executable.replace("\\", "/")
        cmd = re.sub(r'^python3 "[^"]*"', f'"{exe}" "{SCRIPTS.joinpath("followups.py").as_posix()}"', cmd)
        self.set_now(self.t0 + 180)  # 避开同分钟 delivery_id 去重（真实使用中示例不会和上用在同一分钟）
        p = self._run_shlex(cmd)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertTrue(json.loads(p.stdout)["ok"])
        self.assertIn("维生素吃了没", self.bot_deliver_calls()[-1]["message"])

        # prompt 里的 apply JSON 片段逐条真实 apply
        raw_cron = json.loads(re.search(r'(\{"why": "care", "contract": "echo", "subject": "下午训练回音".*?\})', prompt).group(1))
        r = self.run_json("apply", input_text=json.dumps({"add": [raw_cron]}, ensure_ascii=False))
        self.assertEqual(len(r["applied"]["added"]), 1, r)
        raw_share = json.loads(re.search(r'(\{"why": "share".*?\})', prompt).group(1))
        r2 = self.run_json("apply", input_text=json.dumps({"add": [raw_share]}, ensure_ascii=False))
        self.assertEqual(len(r2["applied"]["added"]), 1, r2)
        raw_plain = json.loads(re.search(r'(\{"decisions": \[\{"id": 12, "action": "silent", "next": "1h"\}.*\})', prompt).group(1))
        self.assertTrue(self.run_json("apply", input_text=json.dumps(raw_plain))["ok"])
        conn = self.followups_conn()
        row = conn.execute("SELECT origin, sends, why, contract FROM followups WHERE subject='下午训练回音'").fetchone()
        self.assertEqual((row["origin"], row["sends"], row["why"], row["contract"]), ("cron", 1, "care", "echo"))
        row2 = conn.execute("SELECT origin, share_kind, contract FROM followups WHERE why='share' ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual((row2["origin"], row2["share_kind"], row2["contract"]), ("outing", "news", "notice"))
        conn.close()

        # digest 字段与 prompt 提及词对齐；outing 字段完整
        self.assertIn("digest.chat_budget", prompt)
        self.assertIn("digest.ping.go", prompt)
        for k in ("mode", "chat_budget", "ping", "outing", "mood", "due_count", "new_messages", "cron_fires",
                  "messages", "followups", "daily", "usage", "notes"):
            self.assertIn(k, d)
        for k in ("max", "used", "left", "min_gap_minutes", "gap_ok", "gap_remaining_s", "note"):
            self.assertIn(k, d["chat_budget"])
        self.assertIn("charged_used", d["daily"])
        for k in ("id", "why", "contract", "origin", "share_kind", "due", "held", "held_reason", "replies_since", "sent_text", "max_sends"):
            self.assertIn(k, d["followups"][0] if d["followups"] else {"id": 1})
        # 找当天 outing 窗口验证 focus/recent/weekly
        self.update_settings(outing=True, outing_salt="doc-qa-salt", chat_jitter_minutes=0, chat_min_gap_minutes=0,
                             cooldown_minutes=0, reminder_echo=False, chat_ping=False, mood=False)
        s2 = board.load_settings()
        wts = None
        for i in range(90):
            dsx = (dt.date(2026, 12, 25) + dt.timedelta(days=i)).isoformat()
            plan = gates.outing_day_plan(dsx, s2)
            if plan:
                wts = plan[0][1]
                wid = plan[0][0]
                break
        self.assertIsNotNone(wts)
        dout = self.inproc_digest(now=wts + 30)
        out_meta = dout["outing"]
        self.assertTrue(out_meta["go"] and out_meta["window_id"] == wid)
        self.assertTrue({"focus", "recent", "weekly"} <= set(out_meta))
        self.assertIn(out_meta["focus"], board.interests_list(s2))
        self.assertTrue({"repo_used", "repo_max", "video_used", "video_max"} <= set(out_meta["weekly"]))

        # USAGE / 命令分发 / parser flags / doctor 字段
        init_text = (ROOT / "__init__.py").read_text(encoding="utf-8")
        for kw in ("interests", "pause", "resume", "doctor", "close", "list", "log"):
            self.assertIn(kw, init_text)
        import followups as fu
        parser = fu.build_parser()
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        opts = set()
        for sp in sub.choices.values():
            for a in sp._actions:
                opts.update(a.option_strings)
        for flag in ("--interests", "--daily-chat-max", "--chat-ping", "--no-chat-ping", "--outing-pool-max",
                     "--chat-min-gap-minutes", "--chat-jitter-minutes", "--chat-ping-idle-hours", "--deliver-via",
                     "--assistant-name", "--owner-name", "--dm-target", "--mood", "--no-mood", "--outing", "--no-outing",
                     "--share-daily-max", "--cooldown-minutes", "--quiet-hours", "--capture-interval-minutes"):
            self.assertIn(flag, opts, flag)
        self.assertIn("interests", sub.choices)
        for subcmd in ("send", "silence", "apply", "digest", "setup", "list", "log", "doctor", "close", "cleanup", "interests"):
            self.assertIn(subcmd, sub.choices)
        doc = self.run_json("doctor")
        self.assertTrue(doc["ok"], doc)
        self.assertEqual(doc["checks"]["daily_chat_max"], 2)
        self.assertIn("interests", doc["checks"])
        self.assertIn("chat_ping", doc["checks"])
        # 文档默认值与代码 DEFAULTS 一致
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        install = (ROOT / "docs" / "INSTALL.md").read_text(encoding="utf-8")
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn("1.3.0", install)
        self.assertIn("## [1.3.0]", changelog)
        self.assertIn("## [1.2.0]", changelog)
        for snippet in ("`daily_chat_max` (`2`", "`chat_min_gap_minutes` (`90`", "`chat_jitter_minutes` (`45`",
                        "`chat_ping_idle_hours` (`6`", "`outing_pool_max` (`6`", '{"repo": 1, "video": 2}', "`share_daily_max` (`2`"):
            self.assertIn(snippet, readme, snippet)
        self.assertEqual(board.DEFAULTS["chat_ping"], True)
        self.assertEqual(board.DEFAULTS["mood"], False)
        self.assertEqual(board.DEFAULTS["outing"], False)
        self.assertIn("`daily_chat_max` (`2`", install)
        self.assertIn("`chat_min_gap_minutes` (`90`", install)
        self.assertIn("2 days", readme.lower())


class TestV12QaFixtureAndRhythm(TestEnv):
    def test_fixture_migration_keeps_rows_and_list_works(self):
        src = os.environ.get("HA_FIXTURE_DIR")
        if not src or not os.path.isdir(src):
            self.skipTest("HA_FIXTURE_DIR not set")
        data = self.home / "plugin-data" / "hermes-autonomous"
        data.mkdir(parents=True, exist_ok=True)
        shutil.copy2(os.path.join(src, "followups.db"), data / "followups.db")
        if os.path.isfile(os.path.join(src, "settings.json")):
            shutil.copy2(os.path.join(src, "settings.json"), data / "settings.json")
        raw = sqlite3.connect(str(data / "followups.db"))
        raw.row_factory = sqlite3.Row
        before = {r["id"]: (r["status"], r["why"]) for r in raw.execute("SELECT id, status, why FROM followups").fetchall()}
        raw.close()
        self.assertGreater(len(before), 0)
        conn = board.connect()
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(followups)").fetchall()}
            for c in ("origin", "share_kind", "source", "source_ref", "expires_at", "last_sent_at", "contract"):
                self.assertIn(c, cols)
            after = {r["id"]: (r["status"], r["why"], r["origin"], r["contract"], r["expires_at"], r["last_sent_at"])
                     for r in conn.execute("SELECT * FROM followups").fetchall()}
            self.assertEqual(set(after), set(before))
            for k, (st, why) in before.items():
                self.assertEqual(after[k][:2], (st, why), f"row {k} status/why changed")
                self.assertEqual(after[k][2], "chat", f"old-schema row {k} has no cron source -> chat")
                self.assertIn(after[k][3], ("echo", "notice"))
                if st == "active":
                    self.assertIsNotNone(after[k][4], f"active row {k} missing expires_at")
                if after[k][5] is None and st == "closed":
                    pass
        finally:
            conn.close()
        p_list = self.run_cli("list")
        self.assertEqual(p_list.returncode, 0, p_list.stderr)
        self.assertIn("活跃条目", p_list.stdout)
        p_all = self.run_cli("list", "--all")
        self.assertEqual(p_all.returncode, 0)
        self.assertIn("全部条目", p_all.stdout)
        self.assertEqual(self.run_cli("log").returncode, 0)

    def test_ten_day_cadence_rhythm_simulation(self):
        start = iso_ts("2026-12-21T00:00:00+08:00")
        self.update_settings(daily_chat_max=2, chat_min_gap_minutes=90, chat_jitter_minutes=45,
                             cooldown_minutes=25, capture_interval_minutes=45, share_daily_max=2,
                             chat_ping=True, chat_ping_idle_hours=6, outing_salt="rhythm-qa",
                             mood=True, outing=False, reminder_echo=True, quiet_hours="23:00-08:00")
        self.add_job("j-gym", "健身训练")
        self.add_session("s-qa-wx", source="weixin", user_id="wx-qa", chat_type="dm", started_at=start - 100)
        settings = board.load_settings()
        self.set_bot_mode("settled", reply="好呀，我知道啦")
        conn = board.connect()
        board.kv_set(conn, "watermark", repr(start - 3600))
        conn.commit()

        def fake_deliver(message, delivery_id, timeout_s=20):
            return {"ok": True, "admitted": True, "delivery_id": delivery_id, "status": "settled",
                    "reply": "好呀，我记着呢，回头顺口问一句", "settled": True, "error": None, "ambiguous": False}

        last_hash = None
        wakes = 0
        day_wakes = {}
        day_pings = {}
        ping_results = []
        send_refusals = []
        with mock.patch.object(mainlane, "deliver_to_main", side_effect=fake_deliver):
            for tick in range(10 * 96):
                now = start + tick * 900
                os.environ["AUTONOMY_NOW"] = repr(now)
                local = dt.datetime.fromtimestamp(now, TZ)
                day_idx = int((now - start) // DAY)
                hm = local.hour * 60 + local.minute
                if hm in (12 * 60, 14 * 60, 16 * 60) and day_idx >= 2:
                    res = applylane.process_adds(conn, settings, [{
                        "why": "care", "contract": "echo", "subject": f"关心{day_idx}-{hm}",
                        "key": f"care-{day_idx}-{hm}", "revisit_at": "now"}], now, [])
                    self.assertEqual(len(res[0]), 1)
                    conn.commit()
                elif hm == 15 * 60:
                    res = applylane.process_adds(conn, settings, [{
                        "why": "utility", "contract": "notice", "subject": f"交水电费{day_idx}",
                        "key": f"util-{day_idx}", "revisit_at": "now"}], now, [])
                    self.assertEqual(len(res[0]), 1)
                    conn.commit()
                elif hm == 18 * 60:
                    self.add_cron_fire(f"cron-qa-{day_idx}", "健身训练", "到点锻炼，练完说一声", now)
                elif hm == 22 * 60:
                    self.add_chat("今天还行，随便聊聊", now, source="weixin", user_id="wx-qa", sid="s-qa-wx")

                line = wake_line(now)
                h = hashlib.sha256((line + "\n").encode("utf-8")).hexdigest()
                if h == last_hash:
                    continue
                last_hash = h
                wakes += 1
                day_wakes[day_idx] = day_wakes.get(day_idx, 0) + 1
                if line == "quiet":
                    continue
                d = review.build_digest(conn, settings, now)
                decisions, adds = [], []
                for f in d["cron_fires"]:
                    adds.append({"why": "care", "contract": "echo", "fire_id": f["fire_id"], "subject": "健身回音",
                                 "key": f"echo-{f['fire_id']}", "revisit_at": "+1h"})
                sent_round = False
                for it in d["followups"]:
                    if not it["due"]:
                        continue
                    if it["held"] or not d["may_send"]:
                        decisions.append({"id": it["id"], "action": "silent", "next": "1h"})
                        continue
                    if not sent_round:
                        sr = sender.send_items(conn, settings, str(it["id"]), f"提醒：{it['subject']}", next_arg="2h", now=now)
                        if sr.get("ok") and not sr.get("duplicate"):
                            sent_round = True
                            continue
                        send_refusals.append(sr)
                    decisions.append({"id": it["id"], "action": "silent", "next": "2h"})
                if d["ping"] and d["ping"].get("go") and day_pings.get(day_idx, 0) == 0:
                    day_pings[day_idx] = 1
                    ping_results.append(sender.send_ping(conn, settings, "好久没聊了，随口问一句最近怎么样", now))
                res = review.apply_payload(conn, settings, {"decisions": decisions, "add": adds}, now)
                self.assertTrue(res["ok"], res)
        end = start + 10 * DAY
        rows = conn.execute("SELECT ts, detail FROM events WHERE kind='send' ORDER BY id").fetchall()
        sends = [(float(r["ts"]), json.loads(r["detail"])) for r in rows]
        charged = [(t, d) for t, d in sends if d.get("charged") is True]
        exempt = [(t, d) for t, d in sends if d.get("charged") is not True]
        pings = [(t, d) for t, d in charged if d.get("ping") is True]
        defer_ev = [json.loads(r[0]) for r in conn.execute("SELECT detail FROM events WHERE kind='budget_defer'").fetchall()]
        active_expired = conn.execute("SELECT COUNT(*) FROM followups WHERE status='active' AND expires_at IS NOT NULL AND expires_at < ?",
                                      (end,)).fetchone()[0]
        conn.close()

        def day_of(ts):
            return int((ts - start) // DAY)

        charged_by_day = {}
        exempt_by_day = {}
        ping_by_day = {}
        for t, _ in charged:
            charged_by_day[day_of(t)] = charged_by_day.get(day_of(t), 0) + 1
        for t, _ in exempt:
            exempt_by_day[day_of(t)] = exempt_by_day.get(day_of(t), 0) + 1
        for t, _ in pings:
            ping_by_day[day_of(t)] = ping_by_day.get(day_of(t), 0) + 1
        max_gap_violation = 0.0
        for (t1, _), (t2, _) in zip(charged, charged[1:]):
            max_gap_violation = max(max_gap_violation, 90 * 60 - (t2 - t1))
        night = [t for t, _ in sends if dt.datetime.fromtimestamp(t, TZ).hour >= 23 or dt.datetime.fromtimestamp(t, TZ).hour < 8]
        morning = [t for t, _ in charged if 8 <= dt.datetime.fromtimestamp(t, TZ).hour < 9
                   or (dt.datetime.fromtimestamp(t, TZ).hour == 9 and dt.datetime.fromtimestamp(t, TZ).minute < 30)]
        exact_0800 = [t for t, _ in charged
                      if dt.datetime.fromtimestamp(t, TZ).strftime("%H:%M") == "08:00"]
        # 预算用满后仍有 exempt 正事送达的天数
        late_exempt_days = 0
        for day, cnt in charged_by_day.items():
            last_charged = max(t for t, _ in charged if day_of(t) == day)
            if cnt >= 2 and any(day_of(t) == day and t > last_charged for t, _ in exempt):
                late_exempt_days += 1
        stats = {
            "wakes": wakes, "avg_wakes_per_day": round(wakes / 10.0, 2), "max_day_wakes": max(day_wakes.values()),
            "charged_total": len(charged), "charged_by_day": [charged_by_day.get(i, 0) for i in range(10)],
            "exempt_total": len(exempt), "exempt_by_day": [exempt_by_day.get(i, 0) for i in range(10)],
            "pings": len(pings), "pings_ok": sum(1 for r in ping_results if r.get("ok")),
            "ping_days": [ping_by_day.get(i, 0) for i in range(10)],
            "budget_defer_events": len(defer_ev), "daily_budget_defers": sum(1 for e in defer_ev if e.get("reason") == "daily_budget"),
            "morning_charged": len(morning), "exact_0800_charged": len(exact_0800),
            "late_exempt_days": late_exempt_days, "active_expired": active_expired,
        }
        print(f"\n[10d-v12-rhythm] {json.dumps(stats, ensure_ascii=False)}")

        self.assertLessEqual(max(charged_by_day.values()), 2, charged_by_day)
        self.assertGreaterEqual(len(charged), 10, "10 天内应有稳定的非正事发送")
        self.assertLessEqual(max_gap_violation, 1e-6, "任意两次 charged 间隔必须 >= chat_min_gap_minutes(90)")
        self.assertEqual(night, [], "夜间 0 发送")
        self.assertGreaterEqual(len(exempt), 10, "豁免正事不受预算影响")
        self.assertGreaterEqual(late_exempt_days, 5, "预算已满的日子里 exempt 仍应在 charged 之后送达")
        self.assertLessEqual(max(ping_by_day.values(), default=0), 1, ping_by_day)
        self.assertGreaterEqual(stats["pings_ok"], 1, "10 天模拟内应至少有一次纯闲聊 ping 成功")
        self.assertEqual(exact_0800, [], "预算耗尽后的次日发送不得落在 08:00 准点")
        self.assertGreaterEqual(stats["daily_budget_defers"], 5, "应实际发生预算耗尽延后（而非拖到次日才处理）")
        self.assertGreaterEqual(stats["morning_charged"], 3, "应有被 jitter 分散到 08:00+jitter 的 charged 发送")
        self.assertEqual(send_refusals, [], send_refusals[:5])
        self.assertEqual(active_expired, 0, "过期 active 条目应被 digest cleanup 关闭")
        self.assertLess(stats["avg_wakes_per_day"], 35.0, f"日均唤醒过高：{stats['avg_wakes_per_day']}")
        self.assertEqual(self.bot_deliver_calls(), [])
