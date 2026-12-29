"""独立 QA 红队测试：提示词/CLI 一致性、Hermes monitor 7 天模拟、只读 wake、容错与回执严格性。"""
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

try:
    from helpers import CRON, ROOT, SCRIPTS, TZ, TestEnv, iso_ts
except ImportError:
    from tests.helpers import CRON, ROOT, SCRIPTS, TZ, TestEnv, iso_ts

sys.path.insert(0, str(SCRIPTS))
import board  # noqa: E402
from board import from_iso, parse_time_spec  # noqa: E402
from gates import is_night  # noqa: E402
from intake import clean_user_text  # noqa: E402
from review import apply_payload, build_digest  # noqa: E402
from sender import hermes_command, send_items  # noqa: E402
from wake import wake_line  # noqa: E402


class TestPromptCliConsistency(TestEnv):
    def test_prompt_json_fields_match_review_parser(self):
        prompt = (ROOT / "prompts" / "review.md").read_text(encoding="utf-8")
        snippets = re.findall(r"`(\{.*?\})`", prompt)
        self.assertGreaterEqual(len(snippets), 5, snippets)
        allowed = {
            "id", "action", "outcome", "next", "why", "contract", "subject", "quote",
            "hint", "revisit_at", "fire_id", "source", "source_ref", "key", "decisions",
            "add", "notes", "mood", "code", "origin", "share_kind", "text", "kind",
        }

        def walk(obj):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    self.assertIn(k, allowed, f"prompt field {k} not in review.py parser")
                    walk(v)
            elif isinstance(obj, list):
                for v in obj:
                    walk(v)

        for s in snippets:
            parsed = json.loads(s.replace(": X", ": 1"))
            walk(parsed)

        # 全字段真实落库核对：提示词写的每个字段名 review.py 都真正读取
        self.update_settings(mood=True, chat_jitter_minutes=0)
        self.add_cron_fire("f-field-check", "健身-字段核对", "该锻炼了，练完说一声", self.t0 - 600)
        d = self.run_json("digest")
        self.assertTrue(any(c["fire_id"] == "f-field-check" for c in d["cron_fires"]))
        payload = {
            "decisions": [],
            "add": [
                {"why": "care", "contract": "echo", "subject": "带全字段的提醒", "quote": "原话",
                 "hint": "顺嘴问", "revisit_at": "1h", "next": "2h", "fire_id": "f-field-check", "source": "cron"},
                {"why": "curiosity", "contract": "notice", "subject": "普通话题", "revisit_at": "30m",
                 "key": "k-prompt-check", "source_ref": "ref-prompt-check"},
            ],
            "notes": ["他今天嗓子有点哑"],
            "mood": [{"code": "happy"}],
        }
        res = self.run_json("apply", input_text=json.dumps(payload, ensure_ascii=False))
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(res["applied"]["added"]), 2)
        conn = self.followups_conn()
        r1 = conn.execute("SELECT * FROM followups WHERE id=?", (res["applied"]["added"][0],)).fetchone()
        self.assertEqual((r1["quote"], r1["hint"], r1["source"], r1["source_ref"]),
                         ("原话", "顺嘴问", "cron", "cronfire:f-field-check"))
        # next 优先于 revisit_at：fire 提醒默认给 1h 时传 next=2h 应为 2h
        self.assertAlmostEqual(r1["revisit_at"] - self.t0, 7200, delta=5)
        r2 = conn.execute("SELECT * FROM followups WHERE id=?", (res["applied"]["added"][1],)).fetchone()
        self.assertAlmostEqual(r2["revisit_at"] - self.t0, 1800, delta=5)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM notes WHERE text LIKE '%嗓子有点哑%'").fetchone()[0], 1)
        mood_state = json.loads(board.kv_get(conn, "mood_state"))
        self.assertEqual(mood_state["state"], "normal")
        conn.close()

    def test_real_bash_followups_cli_from_wrapper(self):
        shell = shutil.which("bash") or shutil.which("sh")
        if not shell:
            self.skipTest("bash/sh not available")
        self.update_settings(deliver_via="push")  # 专测 bash CLI 原文/文件/stdin 传输（push 回退路径）
        # 部署形态复制到临时 HERMES_HOME，绝不改项目或 fixture 原件
        pdir = Path(self.home) / "plugins" / "hermes-autonomous"
        shutil.copytree(ROOT / "scripts", pdir / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "prompts", pdir / "prompts")
        sdir = Path(self.home) / "scripts"
        sdir.mkdir(exist_ok=True)
        wrapper = sdir / "followup-digest.py"
        shutil.copy(CRON / "followup-digest.py", wrapper)

        fid1 = self.add_via_apply(why="care", contract="echo", subject="下午康复训练", revisit_at="now")
        fid2 = self.add_via_apply(why="utility", contract="notice", subject="带伞", revisit_at="now")
        fid3 = self.add_via_apply(why="utility", contract="notice", subject="喝水", revisit_at="now")

        p = subprocess.run([sys.executable, str(wrapper)], capture_output=True, text=True,
                           encoding="utf-8", timeout=60, env=os.environ.copy())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("--- REVIEW RULES", p.stdout)
        m = re.search(r"^FOLLOWUPS_CLI = (.+)$", p.stdout, re.M)
        self.assertIsNotNone(m, p.stdout[-500:])
        cli = m.group(1).strip()
        # Linux 下路径本身是 / 分隔；Windows bash 测试转成 POSIX 斜杠等价路径
        cli = cli.replace(str(pdir / "scripts" / "followups.py"), (pdir / "scripts" / "followups.py").as_posix())
        self.assertNotIn("\\", cli)

        def run_bash(cmd, stdin_text=None):
            r = subprocess.run([shell, "-c", cmd], input=stdin_text, capture_output=True,
                               text=True, encoding="utf-8", timeout=60, env=os.environ.copy())
            self.assertEqual(r.returncode, 0, f"cmd={cmd}\nout={r.stdout}\nerr={r.stderr}")
            return json.loads(r.stdout.strip().splitlines()[-1])

        s1 = run_bash(f"{cli} send --ids {fid1} --next 4h --text '中文内容：下午那节练了没？'")
        self.assertTrue(s1["ok"], s1)
        self.assertEqual(self.fake_calls()[-1]["stdin"], "中文内容：下午那节练了没？")

        self.set_now(self.t0 + 31 * 60)  # 越过 25 分钟冷却硬门再发下一条
        tf = self.tmp / "body.txt"
        tf.write_text("从 text-file 发来的中文提醒", encoding="utf-8")
        s2 = run_bash(f"{cli} send --ids {fid2} --text-file '{tf.as_posix()}' --next 4h")
        self.assertTrue(s2["ok"], s2)
        self.assertEqual(self.fake_calls()[-1]["stdin"], "从 text-file 发来的中文提醒")

        self.set_now(self.t0 + 62 * 60)
        s3 = run_bash(f"printf '%s' 'stdin 传来的中文正文' | {cli} send --ids {fid3}")
        self.assertTrue(s3["ok"], s3)
        self.assertEqual(self.fake_calls()[-1]["stdin"], "stdin 传来的中文正文")

        ap = run_bash(f"echo '{{\"decisions\":[{{\"id\":{fid1},\"action\":\"close\",\"outcome\":\"accepted\"}}],\"notes\":[\"bash落库笔记\"]}}' | {cli} apply")
        self.assertTrue(ap["ok"], ap)
        self.assertIn(fid1, ap["applied"]["closed"])

        jf = self.tmp / "apply.json"
        jf.write_text(json.dumps({"add": [{"why": "utility", "contract": "notice", "subject": "文件apply", "revisit_at": "1h"}]}, ensure_ascii=False), encoding="utf-8")
        ap2 = run_bash(f"{cli} apply --file '{jf.as_posix()}'")
        self.assertEqual(len(ap2["applied"]["added"]), 1)

        self.set_now(self.t0 + 93 * 60)
        m1 = self.add_via_apply(why="utility", contract="notice", subject="合并A", revisit_at="now")
        m2 = self.add_via_apply(why="utility", contract="notice", subject="合并B", revisit_at="now")
        sm = run_bash(f"{cli} send --ids {m1},{m2} --next 4h --text '合并一条发出去'")
        self.assertTrue(sm["ok"] and sorted(sm["closed"]) == sorted([m1, m2]), sm)

        sil = run_bash(f"{cli} silence --for 4h --reason '他说最近别发了'")
        self.assertTrue(sil["ok"] and sil["silenced"], sil)
        run_bash(f"{cli} silence --owner-resume")


class TestMonitorSevenDays(TestEnv):
    def test_quiet_transition_and_failure_self_heal_hash_rules(self):
        # 无工作 -> work -> quiet 的每次哈希变化各唤醒一次 agent，quiet 后恒定 hash 不再唤醒
        fid = self.add_via_apply(why="utility", contract="notice", subject="喝口水", revisit_at="now")
        hashes, last_h, runs = [], None, 0
        for t in [self.t0 - 60, self.t0, self.t0 + 60]:
            h = hashlib.sha256((wake_line(t) + "\n").encode("utf-8")).hexdigest()
            if last_h is None or h != last_h:
                runs += 1
                last_h = h
            hashes.append(h)
        self.assertEqual(runs, 2)
        # 处理后变为 quiet：quiet 首次变化再唤醒一次，其后恒 quiet 不再唤醒
        self.inproc_apply({"decisions": [{"id": fid, "action": "close", "outcome": "done"}]})
        for t in [self.t0 + 120, self.t0 + 180, self.t0 + 240]:
            self.assertEqual(wake_line(t), "quiet")

    def test_unhandled_due_auto_snooze_and_hash_suppression(self):
        self.update_settings(chat_jitter_minutes=0)
        # 对齐到 30 分钟桶起点（t0 是 13:00 整）
        fid = self.add_via_apply(why="care", contract="echo", subject="没理会的到期条目", revisit_at="now")
        line = wake_line(self.t0)
        self.assertTrue(line.startswith("work ") and " b" in line, line)
        # 同一 30 分钟桶内两次 15 分钟 tick 字符串完全相同；跨到下一个桶字符串必变（30~45 分钟内自愈）
        self.assertEqual(wake_line(self.t0 + 900), line)
        self.assertNotEqual(wake_line(self.t0 + 1800), line)
        self.assertNotEqual(wake_line(self.t0 + 3600), line)

        # 模型 apply 但没处理到期条目：自动顺延 4h，后续不再因它叫醒
        d = self.inproc_digest(self.t0)
        self.assertIn(fid, [x["id"] for x in d["followups"] if x["due"]])
        res = self.inproc_apply({}, self.t0 + 60)
        self.assertIn(fid, res["applied"]["auto_snoozed"])
        for t in range(1, 9):
            self.assertEqual(wake_line(self.t0 + 60 + t * 900), "quiet")
        conn = self.followups_conn()
        r = conn.execute("SELECT revisit_at FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertAlmostEqual(r["revisit_at"], self.t0 + 60 + 4 * 3600, delta=5)
        conn.close()

    def test_send_without_apply_dedupes_and_cursor_push(self):
        self.add_chat("周五复诊别忘了，帮我记着", self.t0 - 30, source="weixin", user_id="wx-main", sid="s-dedupe")
        d1 = self.run_json("digest")
        self.assertTrue(any("复诊" in m["text"] for m in d1["messages"]))

        # 模型基于这轮消息建了池子条目（外部工具/send 后写库），但忘了 apply 推 watermark
        conn = board.connect()
        nid = board.insert_followup(conn, {"key": "friday-hospital", "why": "care", "contract": "notice", "subject": "周五复诊",
                                           "source_ref": "msg-friday", "revisit_at": self.t0 + 3600,
                                           "expires_at": self.t0 + 8 * 86400}, self.t0)
        conn.commit()
        wm_before = board.kv_float(conn, "watermark", 0)
        conn.close()

        # 没调 apply：watermark 未前进，50 分钟后再次 digest 旧消息仍在
        self.set_now(self.t0 + 50 * 60)
        d2 = self.run_json("digest")
        self.assertTrue(any("复诊" in m["text"] for m in d2["messages"]))

        # 模型再次 add 相同 key 或相同 source_ref：幂等返回已有 id，绝不重复建行
        res = self.run_json("apply", input_text=json.dumps({"add": [
            {"key": "friday-hospital", "why": "care", "subject": "重复周五复诊A"},
            {"source_ref": "msg-friday", "why": "care", "subject": "重复周五复诊B"},
        ]}, ensure_ascii=False))
        self.assertEqual(res["applied"]["added"], [])
        self.assertEqual(res["applied"]["existing"], [nid, nid])
        conn = self.followups_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM followups WHERE subject LIKE '重复周五复诊%' OR subject='周五复诊'").fetchone()[0], 1)
        wm_after = board.kv_float(conn, "watermark", 0)
        self.assertGreater(wm_after, wm_before)  # 本次 apply 已把游标推进到最新消息
        conn.close()

        # 这次 apply 已经把 offered_watermark 写入 watermark，下轮不再看到旧消息
        d3 = self.run_json("digest")
        self.assertFalse(any("复诊" in m["text"] for m in d3["messages"]), (wm_before, wm_after, d3["messages"]))
        self.assertEqual(d3["new_messages"], 0)


class TestWakeReadOnlyAndResilience(TestEnv):
    def test_wake_py_10_calls_never_change_db_bytes(self):
        self.add_job("j1", "吃药提醒")
        self.add_cron_fire("cf-ro-1", "吃药提醒", "该吃药了", self.t0 - 1800)
        fid = self.add_via_apply(why="care", contract="echo", subject="到期回声", revisit_at="now")
        db_file = Path(self.home) / "plugin-data" / "hermes-autonomous" / "followups.db"

        scenarios = [
            (self.t0, {"outing": False, "mood": False}),
            (self.t0 + 60, {"outing": True, "outing_salt": "ro-salt"}),
            (self.t0 + 120, {"outing": False, "reminder_echo": False}),
            (iso_ts("2026-12-24T23:30:00+08:00"), {"outing": True}),
            (self.t0 + 200, {"outing": True, "cooldown_minutes": 60}),
            (self.t0 + 300, {"mood": True, "outing": True}),
            (self.t0 + 360, {"silence": True}),
            (self.t0 + 420, {"silence": False}),
            (self.t0 + 600, {"quiet_hours": "22:00-07:00"}),
            (self.t0 + 900, {"quiet_hours": "23:00-08:00"}),
        ]
        for i, (now, extra) in enumerate(scenarios):
            silence = extra.pop("silence", None)
            base = dict(board.DEFAULTS)
            cur_p = board.settings_path()
            cur = json.loads(cur_p.read_text(encoding="utf-8")) if cur_p.is_file() else {}
            base.update(cur)
            base.update(extra)
            board.save_settings(base)
            if silence is not None:
                c = board.connect()
                board.set_silence(c, now + 3600 if silence else 0, "ro", "model")
                c.commit()
                c.close()
            os.environ["AUTONOMY_NOW"] = repr(now)
            # 关掉可能残留的写连接后再算 hash
            before = hashlib.sha256(db_file.read_bytes()).hexdigest()
            args = [sys.executable, str(SCRIPTS / "wake.py")]
            if i % 3 == 0:
                args += ["--now", repr(now)]
            p = subprocess.run(args, capture_output=True, env=os.environ.copy(), timeout=30)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(p.stdout.decode("utf-8").strip(), wake_line(now))
            after = hashlib.sha256(db_file.read_bytes()).hexdigest()
            self.assertEqual(before, after, f"wake.py 第 {i} 次调用改写了 followups.db 字节！")
        self.assertIsNotNone(fid)
        # 插件找不到时 followup-wake.py 必须 print("quiet") 且 exit 0
        isolated = self.tmp / "isolated"
        isolated.mkdir()
        lone = isolated / "followup-wake.py"
        shutil.copy(CRON / "followup-wake.py", lone)
        env2 = dict(os.environ, HERMES_HOME=str(self.tmp / "empty-hermes-home"))
        pw = subprocess.run([sys.executable, str(lone)], capture_output=True, text=True,
                            encoding="utf-8", env=env2, timeout=30)
        self.assertEqual((pw.returncode, pw.stdout.strip()), (0, "quiet"))

    def test_parse_next_and_apply_bombing(self):
        vals = ["", None, "-5h", "+999d", "tomorrow", 0, -1, 123, True, {}, [], "next"]
        for v in vals:
            ts = parse_time_spec(v, self.t0, 14400, {"timezone": "Asia/Shanghai"})
            self.assertIsNotNone(ts, f"non-no value {v!r} must not be close sentinel")
            self.assertGreater(ts, self.t0, f"malformed {v!r} must fallback to future")
        self.assertIsNone(parse_time_spec("no", self.t0, 14400))
        self.assertAlmostEqual(parse_time_spec("+999d", self.t0, 14400), self.t0 + 14400, delta=2)

        fids = [self.add_via_apply(why="care", contract="echo", subject=f"条目{i}", revisit_at="4h") for i in range(len(vals))]
        decisions = [{"id": fid, "action": "silent", "next": v} for fid, v in zip(fids, vals)]
        decisions.append({"id": fids[0], "action": "silent", "next": "no"})
        res = self.run_json("apply", input_text=json.dumps({
            "decisions": "abc",
            "add": [1, None, {}, {"subject": "好"}],
            "notes": [123, None, "真笔记"],
            "mood": "happy",
        }, ensure_ascii=False))
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["applied"]["added"]), 1)
        self.assertTrue(res["skipped"])

        # 再用畸形 decisions 列表逐条轰炸（含 next 值）+ 一条真正 close("no")
        res2 = self.run_json("apply", input_text=json.dumps({
            "decisions": decisions[:-1] + [{"id": fids[0], "action": "silent", "next": "no"}, "bad", {"id": "xx"}],
            "notes": ["保留我"],
        }, ensure_ascii=False))
        self.assertTrue(res2["ok"], res2)
        self.assertIn(fids[0], res2["applied"]["closed"])
        conn = self.followups_conn()
        for fid in fids[1:]:
            r = conn.execute("SELECT status, revisit_at FROM followups WHERE id=?", (fid,)).fetchone()
            self.assertEqual(r["status"], "active", f"{fid} 不应被畸形 next 关掉")
            self.assertGreater(r["revisit_at"], self.t0)
        notes_txt = [r[0] for r in conn.execute("SELECT text FROM notes").fetchall()]
        self.assertIn("真笔记", notes_txt)
        self.assertNotIn("123", notes_txt)
        conn.close()
        # 完全非法 JSON / 非 dict：exit 2 且不破坏已有数据
        p = self.run_cli("apply", input_text="not-json")
        self.assertEqual(p.returncode, 2)
        self.assertFalse(json.loads(p.stdout)["ok"])


class TestSenderStrictness(TestEnv):
    def _custom_fake_mode(self, payload, rc=0):
        script = self.tmp / "custom_fake_hermes.py"
        script.write_text(
            "import os, sys\n"
            "data = sys.stdin.read()\n"
            "with open(os.environ['FAKE_HERMES_LOG'], 'a', encoding='utf-8') as f:\n"
            "    import json; f.write(json.dumps({'argv': sys.argv[1:], 'stdin': data}, ensure_ascii=False) + '\\n')\n"
            f"sys.stdout.write({json.dumps(json.dumps(payload, ensure_ascii=False))})\n"
            f"sys.exit({rc})\n",
            encoding="utf-8",
        )
        os.environ["AUTONOMY_HERMES_BIN"] = str(script)
        self.env["AUTONOMY_HERMES_BIN"] = str(script)

    def test_receipt_strictness_and_duplicate_send(self):
        self.update_settings(deliver_via="push")
        # 1) rc=0 但 success:false no device -> 失败不记账写 send_errors
        self._custom_fake_mode({"success": False, "error": "no device"}, rc=0)
        fid = self.add_via_apply(why="care", contract="echo", subject="手机推送", revisit_at="now")
        p = self.run_cli("send", "--ids", fid, "--text", "试发")
        self.assertEqual(p.returncode, 1)
        self.assertFalse(json.loads(p.stdout)["ok"])
        conn = self.followups_conn()
        self.assertEqual(conn.execute("SELECT sends FROM followups WHERE id=?", (fid,)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM send_errors").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE kind='send'").fetchone()[0], 0)
        conn.close()

        # 2) push 返回 success:true 无 message_id -> 合成回执成功
        self._custom_fake_mode({"success": True}, rc=0)
        fid_ok = self.add_via_apply(why="utility", contract="notice", subject="正常推送", revisit_at="now")
        r_ok = self.run_json("send", "--ids", fid_ok, "--text", "正常发一条")
        self.assertTrue(r_ok["ok"], r_ok)
        self.assertTrue(r_ok["message_id"].startswith("push-"))

        # 3) 非 push 无 message_id -> 失败
        self.set_now(self.t0 + 3600)
        self.run_json("setup", "--dm-target", "weixin:owner123")
        self._custom_fake_mode({"success": True}, rc=0)
        fid_np = self.add_via_apply(why="utility", contract="notice", subject="微信直发", revisit_at="now")
        p_np = self.run_cli("send", "--ids", fid_np, "--text", "微信无回执")
        self.assertEqual(p_np.returncode, 1)
        conn = self.followups_conn()
        self.assertEqual(conn.execute("SELECT sends FROM followups WHERE id=?", (fid_np,)).fetchone()[0], 0)
        conn.close()

        # 4) 同一批 ids 立刻第二次 send -> 拒绝，假 hermes 只收到 1 次新调用
        self.run_json("setup", "--dm-target", "push")
        self.clear_fake_calls()
        self._custom_fake_mode({"success": True, "message_id": "m-dup"}, rc=0)
        fid_e = self.add_via_apply(why="care", contract="echo", subject="回音防重", revisit_at="now")
        self.set_now(self.t0 + 7200)
        s1 = self.run_json("send", "--ids", fid_e, "--next", "4h", "--text", "第一次回音")
        self.assertTrue(s1["ok"])
        p2 = self.run_cli("send", "--ids", fid_e, "--next", "4h", "--text", "立刻重发")
        self.assertFalse(json.loads(p2.stdout)["ok"])
        self.assertEqual(len(self.fake_calls()), 1)

    def test_hermes_bin_resolution_order(self):
        home_tmp = self.tmp / "fakehome"
        local_bin = home_tmp / ".local" / "bin" / "hermes"
        local_bin.parent.mkdir(parents=True)
        local_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        path_dir = self.tmp / "pathbin"
        path_dir.mkdir()
        path_hermes = path_dir / "hermes"
        path_hermes.write_text("#!/bin/sh\n", encoding="utf-8")
        env_bin = self.tmp / "env-hermes.py"
        env_bin.write_text("", encoding="utf-8")

        with mock.patch("pathlib.Path.home", return_value=home_tmp), \
                mock.patch.dict(os.environ, {"PATH": str(path_dir)}):
            # 1. 有效 env 优先
            with mock.patch.dict(os.environ, {"AUTONOMY_HERMES_BIN": str(env_bin)}):
                self.assertIn(str(env_bin), hermes_command())
            # 2. env 指向不存在文件 -> 落到 PATH
            with mock.patch.dict(os.environ, {"AUTONOMY_HERMES_BIN": str(self.tmp / "missing")}):
                with mock.patch("shutil.which", side_effect=lambda name: str(path_hermes) if name == "hermes" else None):
                    self.assertEqual(hermes_command(), [str(path_hermes)])
            # 3. env 无效且 PATH 找不到 -> 兜底 ~/.local/bin/hermes
            with mock.patch.dict(os.environ, {"AUTONOMY_HERMES_BIN": str(self.tmp / "missing")}):
                with mock.patch("shutil.which", return_value=None):
                    self.assertEqual(hermes_command(), [str(local_bin)])


class TestMultiChannelAndReplies(TestEnv):
    def test_legacy_owner_id_multichannel_groups_and_cron_isolation(self):
        # settings.json 只有旧字段 owner_id
        p = self.home / "plugin-data" / "hermes-autonomous" / "settings.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"owner_id": "uid:1000", "dm_target": "push"}), encoding="utf-8")

        wx_body = "微信私聊：今天把阳台收拾好了"
        qq_body = "哦 你又限流了"
        self.add_chat(wx_body, self.t0 - 40, source="weixin", user_id="wx_user_test_1", sid="wx-o", gateway=True, oob=True)
        self.add_chat(qq_body, self.t0 - 35, source="qqbot", user_id="qq_user_test_1", sid="qq-o", gateway=True)
        self.add_chat("本地 app 私聊", self.t0 - 30, source="local", user_id="uid:1000", sid="lo-o")
        self.add_session("grp-1", source="weixin", user_id="uid:1000", chat_type="group", started_at=self.t0 - 100)
        self.add_message("grp-1", "user", "群聊发言绝不混入", self.t0 - 25)
        self.add_cron_fire("cron-owner-s", "健身-私聊隔离", "四点起来锻炼", self.t0 - 20)
        self.add_message("cron-owner-s", "user", "[IMPORTANT: cron 内部 user 消息绝不混入]", self.t0 - 19)
        self.add_chat("subagent 噪音", self.t0 - 10, source="subagent", user_id="uid:1000", sid="sub-1")

        d = self.run_json("digest")
        by_text = {m["text"]: m["src"] for m in d["messages"]}
        self.assertEqual(by_text.get(wx_body), "weixin")
        self.assertEqual(by_text.get(qq_body), "qqbot")
        self.assertIn("本地 app 私聊", by_text)
        self.assertFalse(any("群聊发言" in t or "cron 内部" in t or "subagent" in t for t in by_text), by_text)
        # cron 原提醒只在 cron_fires，不在 messages（assistant 消息也被 source='cron' 排除）
        self.assertTrue(any(c["fire_id"] == "cron-owner-s" and "四点起来锻炼" in c["text"] for c in d["cron_fires"]))
        self.assertFalse(any("四点起来锻炼" in m["text"] for m in d["messages"]))

    def test_replies_since_strictly_after_last_sent(self):
        fid = self.add_via_apply(why="care", contract="echo", subject="康复训练回音", revisit_at="now")
        self.run_json("send", "--ids", fid, "--next", "4h", "--text", "练了没")
        conn = self.followups_conn()
        ls = conn.execute("SELECT last_sent_at FROM followups WHERE id=?", (fid,)).fetchone()[0]
        conn.close()
        self.add_session("s-rep", source="qqbot", user_id="qq-u", started_at=self.t0 - 100)
        self.add_message("s-rep", "user", "发送前说的话不算回音", ls - 10)
        self.add_message("s-rep", "user", "恰好同一秒也不算", ls)
        for i in range(6):
            self.add_message("s-rep", "user", f"发送后第{i}句", ls + 10 + i * 10)
        self.set_now(ls + 200)
        d = self.run_json("digest")
        item = next(x for x in d["followups"] if x["id"] == fid)
        texts = [r["text"] for r in item["replies_since"]]
        self.assertEqual(len(texts), 5)
        self.assertNotIn("发送前说的话不算回音", texts)
        self.assertNotIn("恰好同一秒也不算", texts)
        self.assertEqual(texts[-1], "发送后第5句")
