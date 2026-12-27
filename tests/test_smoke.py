"""基础冒烟测试：核心链路、多通道剥壳、apply 容错、wake 确定性、cron wrapper。"""
import json
import os
import shutil
import sqlite3
from pathlib import Path

try:
    from helpers import CRON, ROOT, SCRIPTS, TestEnv
except ImportError:
    from tests.helpers import CRON, ROOT, SCRIPTS, TestEnv


class TestSmoke(TestEnv):
    def test_full_core_chain_and_cap(self):
        self.update_settings(chat_jitter_minutes=0, chat_min_gap_minutes=0)
        self.run_json("setup", "--dm-target", "push")
        d0 = self.run_json("digest")
        self.assertIsInstance(d0, dict)
        self.assertEqual(d0["mood"], None)
        self.assertFalse(d0["may_send"] and d0["night"])

        fid = self.add_via_apply(why="care", contract="echo", subject="下午康复训练", revisit_at="now")
        d1 = self.run_json("digest")
        self.assertEqual(d1["mode"], "review")
        item = next(x for x in d1["followups"] if x["id"] == fid)
        self.assertTrue(item["due"])
        self.assertEqual(item["max_sends"], 2)

        s1 = self.run_json("send", "--ids", fid, "--next", "30m", "--text", "四点那节练了没？")
        self.assertTrue(s1["ok"], s1)
        self.assertEqual(s1["sends"][str(fid)], 1)
        calls = self.bot_deliver_calls()
        self.assertEqual(len(calls), 1)
        self.assertIn("四点那节练了没？", calls[0]["message"])
        self.assertEqual(self.fake_calls(), [])
        conn = self.followups_conn()
        row = conn.execute("SELECT * FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual(row["status"], "active")
        self.assertAlmostEqual(row["revisit_at"] - row["sent_at"], 1800, delta=2)

        self.set_now(row["sent_at"] + 31 * 60)
        d2 = self.run_json("digest")
        self.assertTrue(next(x for x in d2["followups"] if x["id"] == fid)["due"])
        s2 = self.run_json("send", "--ids", fid, "--next", "4h", "--text", "再问一次，练了吗")
        self.assertTrue(s2["ok"], s2)
        self.assertIn(fid, s2["closed"])
        row = conn.execute("SELECT status, outcome, sends FROM followups WHERE id=?", (fid,)).fetchone()
        conn.close()
        self.assertEqual((row["status"], row["sends"]), ("closed", 2))
        p3 = self.run_cli("send", "--ids", fid, "--text", "第三次绝不能发")
        self.assertNotEqual(p3.returncode, 0)
        self.assertFalse(json.loads(p3.stdout)["ok"])
        self.assertEqual(len(self.bot_deliver_calls()), 2)
        log_out = self.run_cli("log").stdout
        self.assertIn("累计已发出主动 DM：2 条", log_out)
        self.assertIn("行，这事我知道了", log_out)

    def test_multichannel_shell_strip(self):
        self.add_chat("微信里说肚子疼", self.t0 - 60, source="weixin", user_id="u-wx", gateway=True, oob=True, sid="sw")
        self.add_chat("QQ里说练完了", self.t0 - 50, source="qqbot", user_id="u-qq", gateway=True, sid="sq")
        self.add_chat("app本地被镜像的话", self.t0 - 40, source="local", user_id="u-app", gateway=True, sid="sl")
        self.add_chat("@image:/tmp/pic.png", self.t0 - 30, source="weixin", user_id="u-wx", sid="sw")
        self.add_chat("助手回复了一句", self.t0 - 25, source="weixin", user_id="u-wx", role="assistant", sid="sw")
        self.add_chat("[SILENT]", self.t0 - 20, source="weixin", sid="sw")
        self.add_chat("[CONTEXT COMPACTION] 旧摘要", self.t0 - 15, source="weixin", sid="sw")
        self.add_chat("定时任务内部提示", self.t0 - 10, source="cron", user_id="cron-owner", sid="sc")
        self.add_session("ss", source="subagent", user_id=None, chat_type=None, started_at=self.t0 - 100)
        self.add_message("ss", "user", "子代理消息", self.t0 - 9)
        self.add_session("sg", source="weixin", user_id="u-other", chat_type="group", started_at=self.t0 - 100)
        self.add_message("sg", "user", "群聊里别人的话", self.t0 - 8)

        d = self.run_json("digest")
        texts = [m["text"] for m in d["messages"]]
        self.assertTrue(any("微信里说肚子疼" == t for t in texts), texts)
        self.assertTrue(any("QQ里说练完了" == t for t in texts), texts)
        self.assertTrue(any("@image:/tmp/pic.png" in t for t in texts))
        by_text = {m["text"]: m["src"] for m in d["messages"]}
        self.assertEqual(by_text.get("微信里说肚子疼"), "weixin")
        self.assertEqual(by_text.get("QQ里说练完了"), "qqbot")
        self.assertTrue(all("Gateway message origin" not in t and "OUT-OF-BAND" not in t for t in texts))
        self.assertFalse(any("子代理" in t or "群聊里别人" in t or "定时任务内部" in t for t in texts))
        self.assertEqual(d["mode"], "capture")
        # apply 推游标后再次 digest 不再返回旧消息
        self.run_json("apply", input_text="{}")
        d_next = self.run_json("digest")
        self.assertEqual(d_next["new_messages"], 0)

    def test_apply_resilience_and_snooze(self):
        self.update_settings(chat_jitter_minutes=0)
        p_bad = self.run_cli("apply", input_text="{not json")
        self.assertEqual(p_bad.returncode, 2)
        self.assertFalse(json.loads(p_bad.stdout)["ok"])
        p_arr = self.run_cli("apply", input_text="[1,2]")
        self.assertEqual(p_arr.returncode, 2)

        due_id = self.add_via_apply(why="curiosity", contract="notice", subject="测试顺延", revisit_at="now", next="now")
        self.run_json("digest")
        payload = {
            "decisions": [
                {"id": 999999, "action": "close"},
                {"id": "abc", "action": "close"},
                {"id": due_id, "action": "unknown_action"},
                {"id": due_id, "action": "silent", "next": "完全不认识的时间%%"},
            ],
            "add": [{"subject": ""}, {"why": "care", "contract": "echo", "subject": "有效新增", "revisit_at": "1h"}, "bad"],
            "notes": ["记住他怕辣", "", 123],
        }
        res = self.run_json("apply", input_text=json.dumps(payload, ensure_ascii=False))
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(len(res["skipped"]), 4)
        self.assertEqual(len(res["applied"]["added"]), 1)
        conn = self.followups_conn()
        row = conn.execute("SELECT revisit_at FROM followups WHERE id=?", (due_id,)).fetchone()
        self.assertAlmostEqual(row["revisit_at"], self.t0 + 8 * 3600, delta=10)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 1)
        conn.close()

        # 完全没被提到的 offered due 条目自动顺延 4h
        other = self.add_via_apply(why="care", contract="echo", subject="被遗忘的到期项", revisit_at="now", next="now")
        self.run_json("digest")
        res2 = self.run_json("apply", input_text=json.dumps({"decisions": []}))
        self.assertIn(other, res2["applied"]["auto_snoozed"])

    def test_wake_determinism_and_readonly(self):
        fid = self.add_via_apply(why="utility", contract="notice", subject="吃药提醒", revisit_at="now")
        wake_py = SCRIPTS / "wake.py"
        w1 = self.run_script(wake_py).stdout.strip()
        w2 = self.run_script(wake_py).stdout.strip()
        self.assertTrue(w1.startswith("work "), w1)
        self.assertEqual(w1, w2)
        before = self.followups_conn().execute("SELECT * FROM kv ORDER BY key").fetchall()
        w3 = self.run_script(CRON / "followup-wake.py").stdout.strip()
        after = self.followups_conn().execute("SELECT * FROM kv ORDER BY key").fetchall()
        self.assertEqual(w3, w1)
        self.assertEqual([tuple(r) for r in before], [tuple(r) for r in after])

    def test_cron_wrapper_output(self):
        # 1) 从项目目录直接回退解析
        p = self.run_script(CRON / "followup-digest.py")
        self.assertEqual(p.returncode, 0, p.stderr)
        first_line = p.stdout.splitlines()[0]
        obj = json.loads(first_line)
        self.assertIn("followups", obj)
        self.assertIn("FOLLOWUPS_CLI = python3 ", p.stdout)
        self.assertIn("--- REVIEW RULES", p.stdout)
        self.assertIn("send --ids", p.stdout)

        # 2) 模拟部署到 $HERMES_HOME/plugins/hermes-autonomous + $HERMES_HOME/scripts
        pdir = Path(self.home) / "plugins" / "hermes-autonomous"
        shutil.copytree(SCRIPTS, pdir / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "prompts", pdir / "prompts")
        sdir = Path(self.home) / "scripts"
        sdir.mkdir(exist_ok=True)
        shutil.copy(CRON / "followup-digest.py", sdir / "followup-digest.py")
        shutil.copy(CRON / "followup-wake.py", sdir / "followup-wake.py")
        p2 = self.run_script(sdir / "followup-digest.py")
        self.assertEqual(p2.returncode, 0, p2.stderr)
        obj2 = json.loads(p2.stdout.splitlines()[0])
        self.assertIn("next_watermark", obj2)
        self.assertIn((pdir / "scripts" / "followups.py").as_posix(), p2.stdout)
        w = self.run_script(sdir / "followup-wake.py")
        self.assertEqual(w.returncode, 0)
        self.assertTrue(w.stdout.strip())

    def test_plugin_init_register_and_handlers(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("ha_init_test", ROOT / "__init__.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        calls = {"commands": [], "tools": []}

        class Ctx:
            def register_command(self, name, handler, **kw):
                calls["commands"].append((name, handler))

            def register_tool(self, **kw):
                calls["tools"].append(kw)

        mod.register(Ctx())
        self.assertEqual([c[0] for c in calls["commands"]], ["followups"])
        self.assertEqual([t["name"] for t in calls["tools"]], ["stay_silent"])
        self.assertEqual(calls["tools"][0]["toolset"], "hermes_autonomy")
        os.environ.pop("HERMES_SESSION_USER_ID", None)
        out = calls["commands"][0][1]("")
        self.assertIn("条目", out)
        sres = calls["tools"][0]["handler"]({"reason": "测试安静"})
        self.assertTrue(json.loads(sres)["silenced"])
        rres = calls["commands"][0][1]("resume")
        self.assertFalse(json.loads(rres)["silenced"])
        os.environ["HERMES_SESSION_USER_ID"] = "stranger-not-owner"
        self.assertEqual(calls["commands"][0][1]("list"), mod.DENIED)
        os.environ["HERMES_SESSION_USER_ID"] = "ou_local_test"
        # ou_local_test 不在 owner DM 里仍拒绝；写入 owner DM 后放行
        self.add_chat("主人的话", self.t0 - 10, source="weixin", user_id="ou_owner_dm", sid="own1")
        os.environ["HERMES_SESSION_USER_ID"] = "ou_owner_dm"
        self.assertIn("条目", calls["commands"][0][1]("list"))
        self.assertEqual(calls["commands"][0][1]("unknown-sub"), mod.USAGE)

    def test_name_placeholders_and_owner_name_config(self):
        import mainlane

        # 默认通用称呼：review 占位符替换为“助手”/“主人”，compose_notice 无具体昵称
        p_def = self.run_script(CRON / "followup-digest.py")
        self.assertEqual(p_def.returncode, 0, p_def.stderr)
        rules_def = p_def.stdout.split("--- REVIEW RULES", 1)[1]
        self.assertIn("助手", rules_def)
        self.assertIn("主人", rules_def)
        self.assertNotIn("{{ASSISTANT_NAME}}", rules_def)
        self.assertNotIn("{{OWNER_NAME}}", rules_def)
        notice_def = mainlane.compose_notice([{"subject": "A"}], "要点")
        self.assertIn("不是主人发的", notice_def)
        self.assertIn("跟主人说", notice_def)

        # 自定义称呼写入 settings.json 后注入 prompt 与投递说明
        s = self.run_json("setup", "--assistant-name", "小测", "--owner-name", "阿测")
        self.assertEqual(s["assistant_name"], "小测")
        self.assertEqual(s["owner_name"], "阿测")
        p_custom = self.run_script(CRON / "followup-digest.py")
        self.assertEqual(p_custom.returncode, 0, p_custom.stderr)
        rules_custom = p_custom.stdout.split("--- REVIEW RULES", 1)[1]
        self.assertIn("小测", rules_custom)
        self.assertIn("阿测", rules_custom)
        self.assertNotIn("{{ASSISTANT_NAME}}", rules_custom)
        self.assertNotIn("{{OWNER_NAME}}", rules_custom)
        fid = self.add_via_apply(why="utility", contract="notice", subject="测试称呼", revisit_at="now")
        res = self.inproc_send(fid, "提醒一下")
        self.assertTrue(res["ok"], res)
        delivered = self.bot_deliver_calls()[-1]["message"]
        self.assertIn("不是阿测发的", delivered)
        self.assertIn("跟阿测说", delivered)

        # settings.json 损坏时静默回退默认称呼且不抛异常
        import board
        board.settings_path().write_text("{broken json", encoding="utf-8")
        p_bad = self.run_script(CRON / "followup-digest.py")
        self.assertEqual(p_bad.returncode, 0, p_bad.stderr)
        self.assertIn("助手", p_bad.stdout.split("--- REVIEW RULES", 1)[1])
        self.assertNotIn("{{OWNER_NAME}}", p_bad.stdout)

    def test_doctor_bot_chat_bridge_and_soft_hint(self):
        doc = self.run_json("doctor")
        self.assertIsInstance(doc["checks"]["bot_chat_bridge_available"], bool)
        self.assertTrue(doc["checks"]["bot_chat_bridge_available"])
        self.assertEqual(doc["deliver_via"], "bot_chat")

        import followups
        from unittest import mock
        empty = self.tmp / "no_bridge_home"
        empty.mkdir()
        with mock.patch("pathlib.Path.home", return_value=empty), \
                mock.patch.dict(os.environ, {"HERMES_AGENT_SRC": str(empty)}):
            d_missing = followups._doctor(board_settings := __import__("board").load_settings())
        self.assertFalse(d_missing["checks"]["bot_chat_bridge_available"])
        self.assertIn("hint", d_missing)
        self.assertIn("push", d_missing["hint"])
        # hint 是软提示：同样条件下 deliver_via=push 不带 bot_chat hint
        s_push = dict(board_settings, deliver_via="push", dm_target="push")
        with mock.patch("pathlib.Path.home", return_value=empty), \
                mock.patch.dict(os.environ, {"HERMES_AGENT_SRC": str(empty)}):
            d_push = followups._doctor(s_push)
        self.assertNotIn("hint", d_push)

