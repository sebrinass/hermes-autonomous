"""v1.1 主会话收口：bot_chat 状态机、去重、queued 对账、wake 指纹、apply 修正、tune_cron、红线静态检查。"""
import hashlib
import json
import re
import sys
from pathlib import Path

try:
    from helpers import ROOT, SCRIPTS, TestEnv
except ImportError:
    from tests.helpers import ROOT, SCRIPTS, TestEnv

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import board  # noqa: E402
import mainlane  # noqa: E402
from wake import wake_line  # noqa: E402

WAKE_PY = SCRIPTS / "wake.py"
TUNE_PY = SCRIPTS / "tune_cron.py"


class TestMainlane(TestEnv):
    def test_01_settled_notice_and_echo_store_real_reply(self):
        self.update_settings(chat_min_gap_minutes=0)
        reply = "练完啦？今天腿还是胸，随口跟我说说"
        self.set_bot_mode("settled", reply=reply)
        nid = self.add_via_apply(why="utility", contract="notice", subject="带钥匙提醒", revisit_at="now")
        eid = self.add_via_apply(why="care", contract="echo", subject="训练回音", revisit_at="now")

        s1 = self.inproc_send(nid, "提醒他出门带钥匙")
        self.assertTrue(s1["ok"] and s1["settled"] and s1["via"] == "bot_chat", s1)
        self.assertEqual(s1["main_reply"], reply[:300])
        conn = self.followups_conn()
        r1 = conn.execute("SELECT * FROM followups WHERE id=?", (nid,)).fetchone()
        self.assertEqual((r1["status"], r1["outcome"], r1["sends"]), ("closed", "sent_once", 1))
        self.assertEqual(r1["sent_text"], reply)
        self.assertNotIn("带钥匙", r1["sent_text"])
        self.assertEqual(r1["sent_msg_id"], "botchat:" + s1["delivery_id"])
        ev = json.loads(conn.execute("SELECT detail FROM events WHERE kind='send'").fetchone()[0])
        self.assertEqual(ev["text"], reply)
        self.assertIn("带钥匙", ev["intent"])
        self.assertEqual(ev["via"], "bot_chat")
        conn.close()
        self.assertIn("带钥匙提醒", self.bot_deliver_calls()[0]["message"])
        self.assertIn("提醒他出门带钥匙", self.bot_deliver_calls()[0]["message"])
        conn.close()

        # echo：第一次排 next，第二次自动 close(max_checks)
        conn = self.followups_conn()
        self.set_now(self.t0 + 31 * 60)
        s2 = self.inproc_send(eid, "问他练了没", next_arg="+3h")
        self.assertTrue(s2["ok"], s2)
        row = conn.execute("SELECT status, sends, revisit_at FROM followups WHERE id=?", (eid,)).fetchone()
        self.assertEqual((row["status"], row["sends"]), ("active", 1))
        self.assertAlmostEqual(row["revisit_at"], self.t0 + 31 * 60 + 3 * 3600, delta=5)
        self.set_now(self.t0 + 62 * 60)
        s3 = self.inproc_send(eid, "再问他练了没", next_arg="+3h")
        self.assertTrue(s3["ok"] and eid in s3["closed"], s3)
        row2 = conn.execute("SELECT status, outcome, sends FROM followups WHERE id=?", (eid,)).fetchone()
        self.assertEqual((row2["status"], row2["outcome"], row2["sends"]), ("closed", "max_checks", 2))
        conn.close()
        self.assertEqual(len(self.bot_deliver_calls()), 3)

    def test_02_duplicate_same_minute_only_one_delivery(self):
        self.update_settings(chat_min_gap_minutes=0)
        eid = self.add_via_apply(why="care", contract="echo", subject="维生素回音", revisit_at="now")
        s1 = self.inproc_send(eid, "问他维生素开吃没", next_arg="2h")
        self.assertTrue(s1["ok"])
        # 冷却挡住第二次
        s2 = self.inproc_send(eid, "问他维生素开吃没", next_arg="2h")
        self.assertFalse(s2["ok"])
        # 手动绕过冷却，验证同分钟 delivery_id 查重命中 duplicate
        conn = self.followups_conn()
        board.kv_set(conn, "last_send", "0")
        conn.commit()
        conn.close()
        s3 = self.inproc_send(eid, "问他维生素开吃没", next_arg="2h")
        self.assertTrue(s3.get("duplicate"), s3)
        self.assertEqual(s3["delivery_id"], s1["delivery_id"])
        self.assertEqual(len(self.bot_deliver_calls()), 1)

    def test_03_main_silent_no_send_count_no_cooldown_defer_1h(self):
        self.set_bot_mode("silent")
        fid = self.add_via_apply(why="utility", contract="notice", subject="喝水提醒", revisit_at="now")
        r = self.inproc_send(fid, "提醒喝水")
        self.assertFalse(r["ok"])
        self.assertEqual(r["refused"], "main_silent")
        conn = self.followups_conn()
        row = conn.execute("SELECT status, sends, revisit_at FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual((row["status"], row["sends"]), ("active", 0))
        self.assertAlmostEqual(row["revisit_at"], self.t0 + 3600, delta=5)
        self.assertIsNone(board.kv_get(conn, "last_send"))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM send_errors").fetchone()[0], 1)
        conn.close()
        self.assertEqual(wake_line(self.t0), "quiet")
        self.assertEqual(self.inproc_digest()["due_count"], 0)

    def test_04_failures_and_predial_never_count_send(self):
        for i, mode in enumerate(("predial", "predial_value", "exception", "refused", "no_owner", "failed")):
            self.set_bot_mode(mode)
            fid = self.add_via_apply(why="care", contract="echo", subject=f"失败场景{mode}", revisit_at="now")
            t = self.t0 + i * 60
            self.set_now(t)
            r = self.inproc_send(fid, "试发一条", now=t)
            self.assertFalse(r["ok"], r)
            conn = self.followups_conn()
            row = conn.execute("SELECT sends, sent_at FROM followups WHERE id=?", (fid,)).fetchone()
            self.assertEqual(row["sends"], 0)
            self.assertIsNone(row["sent_at"])
            self.assertIsNone(board.kv_get(conn, "last_send"))
            self.assertGreaterEqual(conn.execute("SELECT COUNT(*) FROM send_errors").fetchone()[0], i + 1)
            conn.close()

    def test_05_queued_then_settled_reconcile_closes_and_updates_reply(self):
        self.set_bot_mode("queued")
        fid = self.add_via_apply(why="utility", contract="notice", subject="缴费通知", revisit_at="now")
        r = self.inproc_send(fid, "提醒缴费")
        self.assertTrue(r.get("ok") and r.get("queued"), r)
        did = r["delivery_id"]
        conn = self.followups_conn()
        row = conn.execute("SELECT status, sends, sent_text FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual((row["status"], row["sends"]), ("active", 1))
        self.assertEqual(row["sent_text"], "（已递主会话，排队中）")
        pending = board.kv_json(conn, "pending_receipts", {})
        self.assertEqual(pending[did]["state"], "pending")
        conn.close()

        # 主会话稍后真正说完了
        real_reply = "刚看到电费单出来了，记得这周抽空缴一下哈"
        self.set_receipt(did, {"status": "settled", "admission_id": "adm-x", "reply": real_reply})
        self.inproc_digest(now=self.t0 + 10)  # <45s 不急查
        conn = self.followups_conn()
        self.assertEqual(conn.execute("SELECT status FROM followups WHERE id=?", (fid,)).fetchone()["status"], "active")
        conn.close()

        self.set_now(self.t0 + 60)
        self.inproc_digest(now=self.t0 + 60)
        conn = self.followups_conn()
        row2 = conn.execute("SELECT status, outcome, sent_text FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual((row2["status"], row2["outcome"]), ("closed", "sent_once"))
        self.assertEqual(row2["sent_text"], real_reply)
        self.assertEqual(board.kv_json(conn, "pending_receipts", {})[did]["result"], "settled")
        conn.close()

    def test_06_queued_failed_reconcile_reverts_once_and_main_silent(self):
        self.set_bot_mode("queued")
        fid = self.add_via_apply(why="care", contract="echo", subject="康复动作练习", revisit_at="now")
        r = self.inproc_send(fid, "问康复动作做了没")
        did = r["delivery_id"]
        self.assertEqual(self.followups_conn().execute("SELECT sends FROM followups WHERE id=?", (fid,)).fetchone()[0], 1)
        self.set_receipt(did, {"status": "failed", "admission_id": "adm-f", "error": "upstream died"})
        self.inproc_digest(now=self.t0 + 60)
        conn = self.followups_conn()
        row = conn.execute("SELECT sends, revisit_at, status FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual((row["sends"], row["status"]), (0, "active"))
        self.assertAlmostEqual(row["revisit_at"], self.t0 + 60 + 1800, delta=5)
        n_rev = conn.execute("SELECT COUNT(*) FROM events WHERE kind='send_reverted'").fetchone()[0]
        self.assertEqual(n_rev, 1)
        conn.close()
        # 再过更久跑 digest 不会二次回退
        self.inproc_digest(now=self.t0 + 3600)
        conn = self.followups_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE kind='send_reverted'").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT sends FROM followups WHERE id=?", (fid,)).fetchone()[0], 0)
        conn.close()

        # 另一例：queued 后回执 settled 但 [SILENT] -> sends 退回、revisit_at 至少顺延 1h、保持 active
        fid2 = self.add_via_apply(why="care", contract="echo", subject="拉伸提醒回音", revisit_at="now")
        t2 = self.t0 + 7200
        self.set_now(t2)
        r2 = self.inproc_send(fid2, "问拉伸做了没", now=t2)
        did2 = r2["delivery_id"]
        self.set_receipt(did2, {"status": "settled", "admission_id": "a2", "reply": "[SILENT]"})
        self.inproc_digest(now=t2 + 60)
        conn = self.followups_conn()
        row2 = conn.execute("SELECT sends, revisit_at, status FROM followups WHERE id=?", (fid2,)).fetchone()
        self.assertEqual((row2["sends"], row2["status"]), (0, "active"))
        self.assertGreaterEqual(row2["revisit_at"], t2 + 60 + 3600 - 5)
        self.assertEqual(board.kv_json(conn, "pending_receipts", {})[did2]["result"], "main_silent")
        conn.close()

    def test_07_old_settings_dm_target_push_still_bot_chat(self):
        p = board.settings_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"dm_target": "push"}), encoding="utf-8")  # 旧 settings.json 只有 dm_target=push
        self.set_bot_mode("settled", reply="主会话亲口说的带伞提醒")
        fid = self.add_via_apply(why="utility", contract="notice", subject="带伞", revisit_at="now")
        p_send = self.run_cli("send", "--ids", fid, "--text", "提醒他带伞", env_extra={"AUTONOMY_HERMES_BIN": "/bin/false"})
        self.assertEqual(p_send.returncode, 0, p_send.stderr + p_send.stdout)
        res = json.loads(p_send.stdout)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["via"], "bot_chat")
        self.assertIsNotNone(re.fullmatch(r"[0-9a-f]{32,64}", res["delivery_id"]), res["delivery_id"])
        self.assertEqual(self.fake_calls(), [])
        self.assertEqual(len(self.bot_deliver_calls()), 1)
        doc = self.run_json("doctor")
        self.assertEqual(doc["deliver_via"], "bot_chat")
        self.assertEqual(doc["checks"]["deliver_via"], "bot_chat")

        # 显式 deliver_via="push" 才走旧 push
        self.update_settings(deliver_via="push")
        self.set_now(self.t0 + 3600)
        fid2 = self.add_via_apply(why="utility", contract="notice", subject="回退推送", revisit_at="now")
        r2 = self.inproc_send(fid2, "走旧 push")
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(len(self.fake_calls()), 1)

    def test_08_send_marks_source_cronfire_seen(self):
        fire_id = "cron-src-fire-1"
        self.add_cron_fire(fire_id, "健身提醒", "该锻炼了", self.t0 - 600)
        conn = board.connect()
        nid = board.insert_followup(conn, {
            "key": "kf-1", "why": "care", "contract": "echo", "subject": "健身回音",
            "revisit_at": self.t0, "expires_at": self.t0 + 86400,
            "source": "cron", "source_ref": f"cronfire:{fire_id}", "sends": 1,
            "sent_at": self.t0 - 600, "last_sent_at": self.t0 - 600,
        }, self.t0)
        board.kv_set(conn, "offered_cron_fires", json.dumps([fire_id]))
        conn.commit()
        conn.close()
        self.set_now(self.t0 + 3600)
        r = self.inproc_send(nid, "追问一句练了没", now=self.t0 + 3600)
        self.assertTrue(r["ok"], r)
        conn = self.followups_conn()
        self.assertIn(fire_id, {x[0] for x in conn.execute("SELECT fire_id FROM seen_fires").fetchall()})
        self.assertEqual(board.kv_json(conn, "offered_cron_fires", ["x"]), [])
        conn.close()

    def test_09_cron_fire_6h_expiry_and_intake_light_dedup(self):
        self.add_cron_fire("old-fire-7h", "健身提醒", "7 小时前的旧提醒", self.t0 - 7 * 3600)
        self.add_cron_fire("fresh-fire-5h", "健身提醒", "5 小时前的提醒", self.t0 - 5 * 3600)
        conn = self.followups_conn()
        fires = [f["fire_id"] for f in __import__("intake").find_cron_fires(conn, board.load_settings(), self.t0)]
        conn.close()
        self.assertNotIn("old-fire-7h", fires)
        self.assertIn("fresh-fire-5h", fires)
        # 纯旧 fire 不会让 wake 一直 work；fresh fire 被 apply 标已读后也立即 quiet
        d_fire = self.inproc_digest()
        self.assertEqual([c["fire_id"] for c in d_fire["cron_fires"]], ["fresh-fire-5h"])
        self.inproc_apply({})  # 清掉 fresh fire 的 offered 标记
        self.assertEqual(wake_line(self.t0), "quiet")

        self.add_chat("重复的一句话", self.t0 + 10, sid="dedup-a")
        self.add_chat("重复的一句话", self.t0 + 10.4, sid="dedup-b")  # int(ts) 相同
        self.add_chat("重复的一句话", self.t0 + 10.2, sid="dedup-c")
        d = self.inproc_digest(now=self.t0 + 60)
        cnt = sum(1 for m in d["messages"] if m["text"] == "重复的一句话")
        self.assertEqual(cnt, 1)

    def test_10_wake_bucket_fingerprint_readonly_and_night_quiet(self):
        self.update_settings(chat_jitter_minutes=0)
        fid = self.add_via_apply(why="care", contract="echo", subject="训练追问", revisit_at="now")
        db_file = board.db_path()
        before = hashlib.sha256(db_file.read_bytes()).hexdigest()
        w0 = wake_line(self.t0)
        self.assertRegex(w0, r"^work [0-9a-f]{16} b\d+$")
        for dt_s in (300, 600, 1200, 1500):  # 均在同一 30 分钟桶内
            self.assertEqual(wake_line(self.t0 + dt_s), w0)
        self.assertNotEqual(wake_line(self.t0 + 1800), w0)  # 跨桶必变
        after = hashlib.sha256(db_file.read_bytes()).hexdigest()
        self.assertEqual(before, after)

        # send 后条目 revisit_at/sends 改变 -> 同桶内指纹立刻变（echo 未到期 -> quiet）
        r = self.inproc_send(fid, "问他练了没", next_arg="4h")
        self.assertTrue(r["ok"])
        self.assertEqual(wake_line(self.t0), "quiet")

        # 夜里 23:00~08:00 有到期货也恒定 quiet
        fid2 = self.add_via_apply(why="utility", contract="notice", subject="夜间也不发", revisit_at="now")
        self.assertIsNotNone(fid2)
        for hhmm in ((23, 0), (23, 45), (0, 30), (7, 50)):
            d = board.dt.datetime.fromtimestamp(self.t0, board.tzinfo(board.load_settings())).replace(
                hour=hhmm[0], minute=hhmm[1], second=0)
            self.assertEqual(wake_line(d.timestamp()), "quiet")

    def test_11_apply_contract_why_fix_and_close_ignores_meta(self):
        self.update_settings(chat_jitter_minutes=0)
        fid = self.add_via_apply(why="curiosity", contract="notice", subject="维生素要不要重新吃", revisit_at="4h")
        r = self.inproc_apply({"decisions": [{"id": fid, "action": "silent", "next": "1h", "contract": "echo", "why": "care"}]})
        self.assertTrue(r["ok"] and fid in r["applied"]["updated"])
        conn = self.followups_conn()
        row = conn.execute("SELECT why, contract, revisit_at FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual((row["why"], row["contract"]), ("care", "echo"))
        self.assertAlmostEqual(row["revisit_at"], self.t0 + 3600, delta=5)

        # update 只改分类不改时间；why=share 强制 contract=notice
        r2 = self.inproc_apply({"decisions": [{"id": fid, "action": "update", "contract": "notice"}]})
        self.assertIn(fid, r2["applied"]["updated"])
        row = conn.execute("SELECT contract, revisit_at FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual(row["contract"], "notice")
        self.assertAlmostEqual(row["revisit_at"], self.t0 + 3600, delta=5)

        self.inproc_apply({"decisions": [{"id": fid, "action": "close", "outcome": "accepted", "contract": "echo"}]})
        row2 = conn.execute("SELECT status, contract FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual((row2["status"], row2["contract"]), ("closed", "notice"))
        conn.close()

    def test_12_prompt_redlines_version_and_quiet_hint(self):
        text = (ROOT / "prompts" / "review.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(text.splitlines()), 200)
        self.assertLessEqual(len(re.findall(r"shell", text, flags=re.I)), 2)
        self.assertNotIn("终端/shell", text)
        self.assertNotIn("执行 shell", text)
        self.assertIn("terminal", text)
        self.assertIn("already_covered", text)
        self.assertIn("main_silent", text)

        plug = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
        self.assertIsNotNone(re.search(r'version: "1\.2\.\d+"', plug), plug)
        self.assertNotIn("update_url", plug)

        d = self.inproc_digest()  # 当前无工作 -> mode quiet
        self.assertEqual(d["mode"], "quiet")
        self.assertIn("quiet_hint", d["usage"])
        self.assertIn("terminal", d["usage"]["note"])
        self.assertIn("维生素", d["usage"]["send_example"])
        self.assertIn("每天 1 粒", d["usage"]["send_example"])
        tpl = d["usage"]["apply_template"]["decisions"][0]
        self.assertIn("contract", tpl)
        self.assertIn("why", tpl)

    def test_13_deliver_botchat_query_never_resends_and_compose_notice(self):
        p = self.run_script(SCRIPTS / "deliver_botchat.py", "--home", str(self.home), "query", "--id", "does-not-exist")
        self.assertEqual(p.returncode, 0, p.stderr)
        obj = json.loads(p.stdout)
        self.assertTrue(obj["ok"] and obj["receipt"] is None)
        self.assertEqual(len(self.bot_deliver_calls()), 0)

        msg_hi = mainlane.compose_notice([{"subject": "A"}, {"subject": "B"}, {"subject": "C"}], "要点正文", {"band": "high"})
        self.assertIn("由头：A；B", msg_hi)
        self.assertNotIn("C；", msg_hi.splitlines()[2])
        self.assertIn("心情不错", msg_hi)
        self.assertIn("要点正文", msg_hi)
        msg_lo = mainlane.compose_notice([{"subject": "A"}], "要点", {"band": "low"})
        self.assertIn("有点蔫", msg_lo)
        self.assertFalse(mainlane.is_admitted({"status": "settled", "message": "other"}, "expected"))
        self.assertIsNone(mainlane.extract_reply({"status": "settled", "reply": " [SILENT] "}))

    def _write_fake_cron_module(self, with_loader=True, loader_name="load_jobs"):
        csrc = self.tmp / "cron_src"
        (csrc / "cron").mkdir(parents=True, exist_ok=True)
        (csrc / "cron" / "__init__.py").write_text("", encoding="utf-8")
        dbj = csrc / "jobs_store.json"
        lines = [
            "import json, os",
            "print('NOISY_CRON_IMPORT')",
            "def _load():",
            "    return json.load(open(os.environ['CRON_STORE'], encoding='utf-8'))",
            "def get_job(jid):",
            "    return _load().get(jid)",
            "def update_job(jid, patch):",
            "    print('NOISY_UPDATE')",
            "    d = _load()",
            "    if jid not in d: raise KeyError(jid)",
            "    d[jid].update(patch)",
            "    with open(os.environ['CRON_STORE'], 'w', encoding='utf-8') as f: json.dump(d, f)",
            "    return d[jid]",
        ]
        if with_loader:
            ret = "[v for v in _load().values()]" if loader_name == "load_jobs" else "{'jobs': list(_load().values())}"
            lines.append(f"def {loader_name}():")
            lines.append("    print('NOISY_LOAD')")
            lines.append(f"    return {ret}")
        (csrc / "cron" / "jobs.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return csrc, dbj

    def test_14_tune_cron_dry_run_update_and_missing_job(self):
        csrc, dbj = self._write_fake_cron_module(with_loader=False)
        dbj.write_text(json.dumps({"job_test_main": {"id": "job_test_main", "enabled_toolsets": None},
                                   "other-job": {"id": "other-job", "enabled_toolsets": ["terminal"]}}), encoding="utf-8")
        env = {"HERMES_AGENT_SRC": str(csrc), "CRON_STORE": str(dbj)}
        pdry = self.run_script(TUNE_PY, "--job-id", "job_test_main", "--dry-run", env_extra=env)
        self.assertEqual(pdry.returncode, 0, pdry.stderr)
        self.assertTrue(json.loads(pdry.stdout)["dry_run"])
        self.assertIsNone(json.loads(dbj.read_text(encoding="utf-8"))["job_test_main"]["enabled_toolsets"])

        pmiss = self.run_script(TUNE_PY, "--job-id", "no-such-job", env_extra=env)
        self.assertNotEqual(pmiss.returncode, 0)

        pok = self.run_script(TUNE_PY, "--job-id", "job_test_main", env_extra=env)
        self.assertEqual(pok.returncode, 0, pok.stderr + pok.stdout)
        obj = json.loads(pok.stdout.strip().splitlines()[-1])
        self.assertEqual(obj["job_id"], "job_test_main")
        self.assertEqual(obj["enabled_toolsets"], ["terminal", "web"])
        stored = json.loads(dbj.read_text(encoding="utf-8"))
        self.assertEqual(stored["job_test_main"]["enabled_toolsets"], ["terminal", "web"])
        self.assertEqual(stored["other-job"]["enabled_toolsets"], ["terminal"])

    def test_15_tune_cron_auto_discovery_success_zero_multi_and_fallback(self):
        unrelated = {"id": "other-job", "name": "unrelated", "script": "other.py", "enabled_toolsets": ["terminal"]}

        # 1) 恰好 1 个匹配（按 script 匹配，名字无关）：dry-run 不改库，正式执行只改它
        csrc, dbj = self._write_fake_cron_module(with_loader=True, loader_name="load_jobs")
        dbj.write_text(json.dumps({
            "job_test_main": {"id": "job_test_main", "name": "custom label", "script": "followup-digest.py", "enabled_toolsets": None},
            "other-job": unrelated,
        }), encoding="utf-8")
        env = {"HERMES_AGENT_SRC": str(csrc), "CRON_STORE": str(dbj)}
        pdry = self.run_script(TUNE_PY, "--dry-run", env_extra=env)
        self.assertEqual(pdry.returncode, 0, pdry.stdout + pdry.stderr)
        dobj = json.loads(pdry.stdout.strip())
        self.assertTrue(dobj["ok"] and dobj["dry_run"] and dobj["job_id"] == "job_test_main")
        self.assertIsNone(json.loads(dbj.read_text(encoding="utf-8"))["job_test_main"]["enabled_toolsets"])
        pok = self.run_script(TUNE_PY, env_extra=env)
        self.assertEqual(pok.returncode, 0, pok.stdout + pok.stderr)
        self.assertEqual(json.loads(pok.stdout.strip())["job_id"], "job_test_main")
        stored = json.loads(dbj.read_text(encoding="utf-8"))
        self.assertEqual(stored["job_test_main"]["enabled_toolsets"], ["terminal", "web"])
        self.assertEqual(stored["other-job"]["enabled_toolsets"], ["terminal"])

        # 2) get_jobs 兜底（无 load_jobs）+ 按 monitor_script 匹配
        csrc2, dbj2 = self._write_fake_cron_module(with_loader=True, loader_name="get_jobs")
        dbj2.write_text(json.dumps({
            "m1": {"id": "m1", "name": "x", "monitor_script": "followup-wake.py"},
            "other-job": unrelated,
        }), encoding="utf-8")
        env2 = {"HERMES_AGENT_SRC": str(csrc2), "CRON_STORE": str(dbj2)}
        pget = self.run_script(TUNE_PY, env_extra=env2)
        self.assertEqual(pget.returncode, 0, pget.stdout + pget.stderr)
        self.assertEqual(json.loads(pget.stdout.strip())["job_id"], "m1")

        # 3) 0 个匹配与 2 个匹配：普通与 --dry-run 均非 0 退出且不写库
        for label, jobs in (
            ("zero", {"other-job": unrelated}),
            ("multi", {
                "m1": {"id": "m1", "name": "proactive follow-ups"},
                "m2": {"id": "m2", "script": "followup-digest.py"},
                "other-job": unrelated,
            }),
        ):
            csrc3, dbj3 = self._write_fake_cron_module(with_loader=True, loader_name="load_jobs")
            payload = json.dumps(jobs)
            dbj3.write_text(payload, encoding="utf-8")
            env3 = {"HERMES_AGENT_SRC": str(csrc3), "CRON_STORE": str(dbj3)}
            for extra in ([], ["--dry-run"]):
                bad = self.run_script(TUNE_PY, *extra, env_extra=env3)
                self.assertNotEqual(bad.returncode, 0, f"{label} {extra} must fail")
                doc = json.loads(bad.stdout.strip())
                self.assertFalse(doc["ok"])
                self.assertIn("--job-id", doc["error"])
                self.assertEqual(dbj3.read_text(encoding="utf-8"), payload)
