"""SPEC §13.8：完整 Hermes monitor sha256 模拟（10 天 960 tick + ~15% 崩溃 + ~15% 偷懒 SILENT 故障注入）。"""
import datetime as dt
import hashlib
import json
import os
import random
import sqlite3
from pathlib import Path

try:
    from helpers import SCRIPTS, TZ, TestEnv, iso_ts
except ImportError:
    from tests.helpers import SCRIPTS, TZ, TestEnv, iso_ts

import sys
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import board  # noqa: E402
from board import from_iso  # noqa: E402
from gates import is_night, send_block, sendable_due_rows  # noqa: E402
from review import apply_payload, build_digest  # noqa: E402
from sender import send_items  # noqa: E402
from wake import wake_line  # noqa: E402


class TestMonitor10DayFaultInjection(TestEnv):
    def test_ten_day_monitor_hash_fault_injection_no_deadlock(self):
        start = iso_ts("2026-12-21T00:00:00+08:00")  # 周一 00:00
        self.add_job("j-gym", "健身训练")
        self.add_job("j-plan", "约明天锻炼")
        self.update_settings(mood=True, outing=True, outing_salt="fault-10d-salt",
                             reminder_echo=True, deliver_via="bot_chat")
        self.set_bot_mode("settled", reply="（助手回复）这事我记着呢，待会儿跟他说。")

        # 主会话 Bot Chat 会话（local dm）+ 微信侧聊
        bot_sid = "bot-chat-main"
        wx_sid = "wx-main"
        self.add_session(bot_sid, source="local", user_id="uid:owner", chat_type="dm", started_at=start - 100)
        self.add_session(wx_sid, source="weixin", user_id="wx-owner", chat_type="dm", started_at=start - 100)

        # 预先确定性排好 10 天的主人聊天时刻表（含 3 分钟一来一回热聊）
        plan_rng = random.Random(20261224)
        chat_events = []  # (ts, sid, role, text)
        for day in range(10):
            day0 = start + day * 86400
            for k in range(4):
                minute = plan_rng.randint(8 * 60 + 30, 22 * 60)
                ts = day0 + minute * 60 + plan_rng.randint(0, 50)
                txt = "刚忙完，歇会儿" if k % 2 == 0 else ("帮我记着后天交水电费" if k == 1 else "今天天气不错")
                chat_events.append((ts, wx_sid, "user", txt))
                chat_events.append((ts + 40, wx_sid, "assistant", "好呀，我记着呢"))
            if day % 2 == 1:  # 部分时段热聊：3 分钟一来一回
                base_min = plan_rng.choice([11 * 60 + 55, 18 * 60 + 55, 20 * 60 + 50])
                for j in range(3):
                    u_ts = day0 + (base_min + j * 3) * 60
                    chat_events.append((u_ts, bot_sid, "user", f"热聊第{j}句：在吗"))
                    chat_events.append((u_ts + 50, bot_sid, "assistant", f"在呀第{j}句"))
            if day % 2 == 1:  # 一半天数健身后主人主动回报练完
                chat_events.append((day0 + (17 * 60 + 5) * 60, bot_sid, "user", "今天练完了，还挺爽"))
            if day in (3, 6, 8):  # 主会话助手已经主动问过健身：插件应 already_covered 关闭
                chat_events.append((day0 + (16 * 60 + 40) * 60, bot_sid, "assistant", "（主会话）我已问过他今天练得咋样啦，健身这事先别催"))
        chat_events.sort(key=lambda x: x[0])
        chat_cursor = 0

        conn = board.connect()
        board.kv_set(conn, "watermark", repr(start - 3600))
        conn.commit()

        total_ticks = 10 * 24 * 4  # 960 个 15 分钟 tick
        last_hash = None
        agent_runs, quiet_wakes = 0, 0
        crash_rounds, lazy_rounds = 0, 0
        self_heal_wakes, self_heal_episodes = 0, 0
        unhealed_faults = []  # [(ts, ...)] 尚未被正常轮次接手的故障
        normal_rounds = 0
        send_ok_rounds = 0
        max_due_no_wake_gap_min = 0.0
        last_agent_wake_ts = None
        minute_success_keys = set()

        for tick in range(total_ticks):
            now = start + tick * 900
            os.environ["AUTONOMY_NOW"] = repr(now)
            local = dt.datetime.fromtimestamp(now, TZ)
            day_idx = int((now - start) // 86400)

            # 每天 16:00 健身需要回音；21:00 约明天锻炼（询问意向不需追问）
            if local.hour == 16 and local.minute == 0:
                self.add_cron_fire(f"cron-gym-{day_idx}", "健身训练", "四点到了，起来练一下，练完跟我说一声", now)
            if local.hour == 21 and local.minute == 0:
                self.add_cron_fire(f"cron-plan-{day_idx}", "约明天锻炼", "明天大概几点练？练上肢还是腿？", now)

            while chat_cursor < len(chat_events) and chat_events[chat_cursor][0] <= now:
                cts, csid, crole, ctxt = chat_events[chat_cursor]
                if cts > now - 900:
                    self.add_message(csid, crole, ctxt, cts)
                chat_cursor += 1

            stdout_line = wake_line(now)
            h = hashlib.sha256((stdout_line + "\n").encode("utf-8")).hexdigest()

            # 死锁度量：存在“未被人为门控拦截的可发 due 条目”时，距上次 agent 唤醒尝试的最大间隔
            s_now = board.load_settings()
            cchk = self.followups_conn()
            due_unheld = bool(sendable_due_rows(cchk, s_now, now)) and not send_block(cchk, s_now, now)[0]
            cchk.close()
            if last_hash is None:
                last_hash = h
                last_agent_wake_ts = now
                continue
            if h == last_hash:
                if due_unheld and last_agent_wake_ts is not None and not is_night(s_now, now):
                    gap_min = (now - last_agent_wake_ts) / 60.0
                    max_due_no_wake_gap_min = max(max_due_no_wake_gap_min, gap_min)
                continue  # monitor 哈希相同：完全抑制 agent，不跑 digest，不花 token

            last_hash = h  # Hermes 在跑 agent 之前先更新 last_output_hash（崩溃也不因此重试）
            last_agent_wake_ts = now
            agent_runs += 1

            if stdout_line == "quiet":
                # quiet 首次出现哈希变化唤醒一次，模型快路径秒回 [SILENT] 零工具调用
                quiet_wakes += 1
                continue

            u = plan_rng.random()
            if u < 0.15:
                # 注入故障 1：模拟模型调 shell 工具触发上游 APIError 崩掉（没 apply 没 send）
                crash_rounds += 1
                unhealed_faults.append(now)
                continue
            if u < 0.30:
                # 注入故障 2：模型偷懒直接 [SILENT] 不调 apply
                lazy_rounds += 1
                unhealed_faults.append(now)
                continue

            # 正常模型策略轮（按 review.md 规则）
            normal_rounds += 1
            if unhealed_faults:
                self_heal_wakes += 1
                self_heal_episodes += len(unhealed_faults)
                unhealed_faults.clear()

            d = build_digest(conn, s_now, now)
            decisions, adds = [], []
            sent_this_round = False

            # 主会话已覆盖判断（主会话 assistant 明确说已问过健身）
            covered_by_main = any(m["role"] == "assistant" and m["src"] == "local" and "我已问过" in m["text"]
                                  for m in d["messages"] if from_iso(m["t"], s_now) >= now - 2 * 3600)

            # 热聊判断：最近 3 分钟内同时有 user 和 assistant 来往
            recent3 = [m for m in d["messages"] if from_iso(m["t"], s_now) >= now - 180]
            hot_chat = any(m["role"] == "user" for m in recent3) and any(m["role"] == "assistant" for m in recent3)

            # cron_fires 处理：健身需要回音建 echo；约明天询问意向不建
            for f in d["cron_fires"]:
                deliv = from_iso(f["delivered_at"], s_now)
                if "约明天" in f["job_name"] or "几点练" in f["text"]:
                    continue
                if "健身" in f["job_name"]:
                    already_answered = any(m["role"] == "user" and from_iso(m["t"], s_now) > deliv
                                           and ("练完" in m["text"]) for m in d["messages"])
                    if already_answered or covered_by_main:
                        continue
                    adds.append({"why": "care", "contract": "echo", "source": "cron",
                                 "fire_id": f["fire_id"], "key": f"echo-{f['fire_id']}",
                                 "subject": f["job_name"] + " 回音", "revisit_at": "+1h", "next": "+1h"})

            for it in d["followups"]:
                reps_txt = " ".join(r["text"] for r in it["replies_since"])
                if any(w in reps_txt for w in ("练完了", "吃过了", "不用了")):
                    decisions.append({"id": it["id"], "action": "close", "outcome": "accepted"})
                    continue
                if it["subject"].find("健身") >= 0 and covered_by_main:
                    decisions.append({"id": it["id"], "action": "close", "outcome": "already_covered"})
                    continue
                if not it["due"]:
                    continue
                if d["may_send"] and not it["held"] and not sent_this_round:
                    if hot_chat and it["why"] in ("share", "curiosity"):
                        decisions.append({"id": it["id"], "action": "silent", "next": "+30m"})
                        continue
                    intent = f"关心要点：{it['subject']}（#{it['id']}），语气自然随口"
                    sr = send_items(conn, s_now, str(it["id"]), intent, next_arg="2h", now=now)
                    if sr.get("ok") and not sr.get("duplicate"):
                        key = (int(now // 60), str(it["id"]), intent)
                        self.assertNotIn(key, minute_success_keys, "同一分钟绝不重复投递同一 intent")
                        minute_success_keys.add(key)
                        sent_this_round = True
                        send_ok_rounds += 1
                        # FakeBotChat：主会话收到 intent 后由助手本人在 Bot Chat 写一条 assistant 发言
                        if sr.get("main_reply"):
                            self.add_message(bot_sid, "assistant", sr["main_reply"], now)
                    else:
                        decisions.append({"id": it["id"], "action": "silent", "next": "1h"})
                else:
                    nxt = "8h" if it["held_reason"] == "share_daily_cap" else ("30m" if it["held_reason"] == "cooling" else "1h")
                    decisions.append({"id": it["id"], "action": "silent", "next": nxt})

            if d["outing"] and d["outing"].get("go") and day_idx % 2 == 0:
                wid = d["outing"]["window_id"]
                adds.append({"why": "share", "contract": "notice", "origin": "outing", "share_kind": "other",
                             "source": "outing", "key": f"share-{wid}", "subject": "路边猫咖来了一只异瞳白猫",
                             "quote": "真实原文：店里新来了一只蓝黄异瞳白猫，特别亲人",
                             "hint": "像随口分享一样跟他说", "revisit_at": "+1d"})

            for m in d["messages"]:
                if m["role"] == "user" and "交水电费" in m["text"]:
                    adds.append({"why": "utility", "contract": "notice", "subject": "交水电费提醒",
                                 "key": f"bill-{m['id']}", "revisit_at": "+3h"})

            # 一轮最多一次 apply；处理完新消息/火/到期项必 apply
            res = apply_payload(conn, s_now, {"decisions": decisions, "add": adds}, now)
            self.assertTrue(res["ok"], res)

        # ---- 汇总与硬断言 ----
        rows = conn.execute("SELECT * FROM followups").fetchall()
        dm_events = conn.execute("SELECT ts, detail FROM events WHERE kind='send'").fetchall()
        settings_end = board.load_settings()
        night_dms = sum(1 for e in dm_events if is_night(settings_end, e["ts"]))
        bot_deliveries = self.bot_deliver_calls()
        night_bot_deliveries = sum(1 for c in bot_deliveries if is_night(settings_end, c["sim_ts"]))
        self.assertEqual(len(bot_deliveries), send_ok_rounds, "每次落定成功投递恰好一次真实 deliver_botchat 子进程投递")

        # cron fire 插件追问 ≤1 次 DM
        cron_item_ids = {r["id"] for r in rows if (r["source_ref"] or "").startswith("cronfire:")}
        id_dm = {}
        share_by_day = {}
        for e in dm_events:
            det = json.loads(e["detail"])
            for iid in det.get("ids", []):
                id_dm[iid] = id_dm.get(iid, 0) + 1
            day_str = dt.datetime.fromtimestamp(e["ts"], TZ).strftime("%Y-%m-%d")
            if "share" in (det.get("whys") or []):
                share_by_day[day_str] = share_by_day.get(day_str, 0) + 1
        for cid in cron_item_ids:
            self.assertLessEqual(id_dm.get(cid, 0), 1, f"cron 条目 #{cid} 插件追问超过 1 次")

        daily_wakes = agent_runs / 10.0
        print(f"\n[10d-fault-monitor] total_ticks={total_ticks} agent_runs={agent_runs} daily_avg_wakes={daily_wakes:.2f} "
              f"crash_rounds={crash_rounds} lazy_rounds={lazy_rounds} self_heal_wakes={self_heal_wakes} "
              f"self_heal_episodes={self_heal_episodes} bot_deliveries={len(bot_deliveries)} night_deliveries={night_bot_deliveries} "
              f"cron_followup_items={len(cron_item_ids)} max_due_no_wake_gap_min={max_due_no_wake_gap_min:.1f}")

        self.assertEqual(night_dms, 0)
        self.assertEqual(night_bot_deliveries, 0, "夜间（23:00-08:00）向主会话投递次数必须为 0")
        self.assertLess(max_due_no_wake_gap_min, 65.0, "有未处理可发到期事项时，绝不允许超过 65 分钟没有任何唤醒尝试")
        self.assertLess(daily_wakes, 45.0, f"日均唤醒 {daily_wakes:.2f} 需 < 45")
        self.assertGreater(crash_rounds, 10, "必须确实注入了足够量的崩溃故障")
        self.assertGreater(lazy_rounds, 10, "必须确实注入了足够量的偷懒 SILENT 故障")
        self.assertGreater(self_heal_wakes, 0, "必须有因模型崩掉/偷懒后的成功自愈重醒")
        self.assertGreater(send_ok_rounds, 5, "10 天内应有正常的主动投递发生")
        self.assertTrue(all(v <= int(settings_end.get("share_daily_max") or 2) for v in share_by_day.values()), share_by_day)
        self.assertEqual(self.fake_calls(), [], "bot_chat 默认模式绝不调用旧 hermes send")
        conn.close()
