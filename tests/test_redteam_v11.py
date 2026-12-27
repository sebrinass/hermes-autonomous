"""QA 独立挑刺测试（v1.1 补丁）：echo 防自关、ambiguous 对账 counted=False、批量回执、Git Bash CLI、tune_cron、黑盒闭环。"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

try:
    from helpers import CRON, ROOT, SCRIPTS, TestEnv, iso_ts
except ImportError:
    from tests.helpers import CRON, ROOT, SCRIPTS, TestEnv, iso_ts

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import board  # noqa: E402
import mainlane  # noqa: E402

WAKE_PY = SCRIPTS / "wake.py"
TUNE_PY = SCRIPTS / "tune_cron.py"


def find_git_bash():
    """找 PortableGit/MSYS bash.exe，排除 WindowsApps 与 System32 下的 WSL bash。"""
    cands = []
    w = shutil.which("bash")
    if w:
        cands.append(w)
    for p in os.environ.get("PATH", "").split(os.pathsep):
        if not p:
            continue
        for bp in (Path(p) / "bash.exe", Path(p).parent / "usr" / "bin" / "bash.exe"):
            if bp.is_file():
                cands.append(str(bp))
    seen = set()
    for c in cands:
        norm = os.path.normpath(c)
        low = norm.lower()
        if low in seen:
            continue
        seen.add(low)
        if "windowsapps" in low or "system32" in low:
            continue
        if os.path.isfile(norm):
            return norm
    return None


class TestRedteamV11(TestEnv):
    # ---- 2. 防“自己关自己” already_covered ----
    def test_01_already_covered_rejected_for_botchat_delivered_items(self):
        self.update_settings(chat_jitter_minutes=0)
        self.set_bot_mode("settled", reply="维生素吃了没")
        r_add = self.run_json("apply", input_text=json.dumps({
            "add": [{"why": "care", "contract": "echo", "subject": "维生素跟进", "revisit_at": "+4h"}]
        }, ensure_ascii=False))
        fid = r_add["applied"]["added"][0]

        s = self.run_json("send", "--ids", str(fid), "--next", "4h", "--text", "问他维生素吃了没", check=True)
        self.assertTrue(s["ok"], s)
        conn = self.followups_conn()
        row0 = conn.execute("SELECT * FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertTrue(str(row0["sent_msg_id"]).startswith("botchat:"))
        rev_before, sends_before = row0["revisit_at"], row0["sends"]
        conn.close()

        # 模型把插件自己刚说过的 assistant 原话误判为 already_covered
        t_later = self.t0 + 600
        self.set_now(t_later)
        res = self.run_json("apply", input_text=json.dumps({
            "decisions": [{"id": fid, "action": "close", "outcome": "already_covered"}]
        }))
        self.assertNotIn(fid, res["applied"]["closed"])
        sk = [x for x in res["skipped"] if x.get("id") == fid]
        self.assertTrue(sk, res)
        self.assertIn("already delivered via bot_chat", sk[0].get("reason", "") + sk[0].get("error", ""))
        conn = self.followups_conn()
        row1 = conn.execute("SELECT status, sends, revisit_at FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual((row1["status"], row1["sends"]), ("active", sends_before))
        self.assertAlmostEqual(row1["revisit_at"], rev_before, delta=1)
        conn.close()

        # 未被插件 bot_chat 递过的条目（sends=0）仍可用 already_covered 关闭
        r_add2 = self.run_json("apply", input_text=json.dumps({
            "add": [{"why": "curiosity", "contract": "echo", "subject": "明天几点练", "revisit_at": "+4h"}]
        }, ensure_ascii=False))
        fid2 = r_add2["applied"]["added"][0]
        res2 = self.run_json("apply", input_text=json.dumps({
            "decisions": [{"id": fid2, "action": "close", "outcome": "already_covered"},
                          {"id": fid, "action": "silent", "next": "1h"}]
        }))
        self.assertIn(fid2, res2["applied"]["closed"])
        self.assertIn(fid, res2["applied"]["updated"])
        conn = self.followups_conn()
        self.assertEqual(conn.execute("SELECT status FROM followups WHERE id=?", (fid2,)).fetchone()[0], "closed")
        row_fid = conn.execute("SELECT status, revisit_at FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual(row_fid["status"], "active")
        self.assertAlmostEqual(row_fid["revisit_at"], t_later + 3600, delta=5)
        # accepted 也不受限制
        self.inproc_apply({"decisions": [{"id": fid, "action": "close", "outcome": "accepted"}]})
        self.assertEqual(conn.execute("SELECT status FROM followups WHERE id=?", (fid,)).fetchone()[0], "closed")
        conn.close()

        prompt = (ROOT / "prompts" / "review.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(prompt.splitlines()), 200)
        self.assertLessEqual(len(re.findall(r"shell", prompt, flags=re.I)), 2)
        self.assertIn("回声", prompt)
        self.assertIn("botchat:", prompt)

    # ---- 3. ambiguous deliver + counted=False reconcile 三种结果 ----
    def test_02_ambiguous_deliver_and_counted_false_reconcile(self):
        self.set_bot_mode("exception")  # 非 ValueError 的 deliver 阶段异常 -> ambiguous
        ids = []
        for subj in ("维生素异常对账A", "维生素异常对账B", "维生素异常对账C"):
            r = self.run_json("apply", input_text=json.dumps({
                "add": [{"why": "care", "contract": "echo", "subject": subj, "revisit_at": "now"}]
            }, ensure_ascii=False))
            ids.append(r["applied"]["added"][0])

        dids, ts_deliver = [], self.t0
        for i, fid in enumerate(ids):
            p = self.run_json("send", "--ids", str(fid), "--next", "4h", "--text", f"异常草稿{i}", check=False)
            self.assertFalse(p["ok"])
            self.assertTrue(p.get("ambiguous"), p)
            dids.append(p["delivery_id"])
            conn = self.followups_conn()
            row = conn.execute("SELECT sends, sent_at, revisit_at FROM followups WHERE id=?", (fid,)).fetchone()
            self.assertEqual((row["sends"], row["sent_at"]), (0, None))
            self.assertAlmostEqual(row["revisit_at"], ts_deliver + 1800, delta=2)
            err = conn.execute("SELECT error FROM send_errors ORDER BY id DESC LIMIT 1").fetchone()[0]
            self.assertIn("ambiguous_deliver", err)
            pend = board.kv_json(conn, "pending_receipts", {})
            conn.close()
            self.assertIn(dids[-1], pend)
            self.assertIs(pend[dids[-1]]["counted"], False)
            self.assertEqual(pend[dids[-1]]["next_arg"], "4h")
            self.assertEqual(pend[dids[-1]]["state"], "pending")

        # 确认 last_send 未被 ambiguous 失败设置
        conn = self.followups_conn()
        self.assertIsNone(board.kv_get(conn, "last_send"))
        conn.close()

        # 事后对端真实回执：A settled 有效 reply；B 终态 failed；C settled 但 [SILENT]
        self.set_receipt(dids[0], {"status": "settled", "admission_id": "admA", "reply": "维生素每天 1 粒别忘啦"})
        self.set_receipt(dids[1], {"status": "failed", "admission_id": "admB", "error": "late upstream fail"})
        self.set_receipt(dids[2], {"status": "settled", "admission_id": "admC", "reply": "[SILENT]"})

        t_rec = self.t0 + 60
        self.set_now(t_rec)
        d = self.run_json("digest")
        self.assertIsInstance(d, dict)

        conn = self.followups_conn()
        ra = conn.execute("SELECT * FROM followups WHERE id=?", (ids[0],)).fetchone()
        self.assertEqual(ra["sends"], 1)  # 只补加 1 次
        self.assertEqual(ra["sent_text"], "维生素每天 1 粒别忘啦")
        self.assertAlmostEqual(ra["sent_at"], ts_deliver, delta=1)
        self.assertAlmostEqual(ra["last_sent_at"], ts_deliver, delta=1)
        self.assertEqual(ra["sent_msg_id"], "botchat:" + dids[0])
        self.assertEqual(ra["status"], "active")

        rb = conn.execute("SELECT sends, revisit_at, status FROM followups WHERE id=?", (ids[1],)).fetchone()
        self.assertEqual((rb["sends"], rb["status"]), (0, "active"))  # 未加过 sends，不能退成负数或误减
        self.assertGreaterEqual(rb["revisit_at"], t_rec + 1800 - 2)

        rc = conn.execute("SELECT sends, revisit_at, status FROM followups WHERE id=?", (ids[2],)).fetchone()
        self.assertEqual((rc["sends"], rc["status"]), (0, "active"))
        self.assertGreaterEqual(rc["revisit_at"], t_rec + 3600 - 2)
        pend = board.kv_json(conn, "pending_receipts", {})
        self.assertEqual(pend[dids[1]]["result"], "failed_reverted")
        self.assertEqual(pend[dids[2]]["result"], "main_silent")
        conn.close()

        # 验证三种 reconcile 都在同一个批量子进程里完成（read 的 pid 唯一）
        reads = [c for c in self.bot_calls() if c.get("op") == "read" and c.get("delivery_id") in dids]
        self.assertEqual(len(reads), 3, reads)
        self.assertEqual(len({c["pid"] for c in reads}), 1, reads)

        # 再过一段时间重复 digest，sends 绝不二次累加
        self.set_now(t_rec + 3600)
        self.run_json("digest")
        conn = self.followups_conn()
        self.assertEqual(conn.execute("SELECT sends FROM followups WHERE id=?", (ids[0],)).fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT sends FROM followups WHERE id=?", (ids[1],)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT sends FROM followups WHERE id=?", (ids[2],)).fetchone()[0], 0)
        conn.close()

        # predial ValueError 不标 ambiguous
        self.set_bot_mode("predial_value")
        r_pre = mainlane.deliver_to_main("predial test", "0" * 32, timeout_s=1)
        self.assertFalse(r_pre["ok"])
        self.assertFalse(r_pre["ambiguous"])
        self.set_bot_mode("exception")
        r_exc = mainlane.deliver_to_main("exc test", "1" * 32, timeout_s=1)
        self.assertTrue(r_exc["ambiguous"])

    # ---- 7. 批量 query_deliveries 接口 + digest 性能 ----
    def test_03_batch_query_and_digest_perf_under_60_active(self):
        adds = [{"why": "care", "contract": "echo", "subject": f"批量条目{i}", "revisit_at": "+4h"} for i in range(60)]
        r = self.run_json("apply", input_text=json.dumps({"add": adds}, ensure_ascii=False))
        fids = r["applied"]["added"]
        self.assertEqual(len(fids), 60)

        # 构造 10 条 pending_receipts：3 done、2 太新（<45s 不查）、5 到期 pending（同一次子进程批量查）
        import hashlib
        labels = (["done-did-0", "done-did-1", "done-did-2", "young-did-3", "young-did-4"]
                  + ["p-settle-1", "p-settle-2", "p-failed", "p-silent", "p-unknown"])
        hid = {k: hashlib.md5(k.encode("utf-8")).hexdigest() for k in labels}
        unknown_hid = hashlib.md5(b"does-not-exist-at-all").hexdigest()
        pend = {}
        for i in range(3):
            pend[hid[f"done-did-{i}"]] = {"ids": [fids[i]], "ts": self.t0 - 300, "state": "done", "result": "settled", "counted": True}
        for i in range(3, 5):
            pend[hid[f"young-did-{i}"]] = {"ids": [fids[i]], "ts": self.t0 - 5, "state": "pending", "next_arg": None, "counted": True}
        specs = [
            (hid["p-settle-1"], fids[10], {"status": "settled", "admission_id": "x1", "reply": "批量回复1"}, True),
            (hid["p-settle-2"], fids[11], {"status": "settled", "admission_id": "x2", "reply": "批量回复2"}, True),
            (hid["p-failed"], fids[12], {"status": "failed", "admission_id": "x3", "error": "fail"}, True),
            (hid["p-silent"], fids[13], {"status": "settled", "admission_id": "x4", "reply": "[SILENT]"}, True),
            (hid["p-unknown"], fids[14], None, False),  # 查不到回执，不影响其它记录
        ]
        for did, fid, recp, counted in specs:
            pend[did] = {"ids": [fid], "ts": self.t0 - 120, "state": "pending", "next_arg": "4h", "counted": counted}
            if recp:
                self.set_receipt(did, recp)

        conn = board.connect()
        board.kv_set(conn, "pending_receipts", json.dumps(pend, ensure_ascii=False))
        conn.commit()
        conn.close()

        t_start = time.perf_counter()
        d = self.run_json("digest")
        elapsed = time.perf_counter() - t_start
        self.assertLess(elapsed, 5.0, f"digest took {elapsed:.2f}s with 60 active + 10 pending_receipts")
        self.assertEqual(len(d["followups"]), 60)

        conn = self.followups_conn()
        pend_after = board.kv_json(conn, "pending_receipts", {})
        self.assertEqual(sum(1 for v in pend_after.values() if v.get("state") == "done"), 3 + 4)
        self.assertEqual(pend_after[hid["young-did-3"]]["state"], "pending")
        self.assertEqual(pend_after[hid["young-did-4"]]["state"], "pending")
        self.assertEqual(pend_after[hid["p-unknown"]]["state"], "pending")  # 无回执保留待下次查
        conn.close()

        reads = [c for c in self.bot_calls() if c.get("op") == "read"]
        self.assertEqual({c["delivery_id"] for c in reads}, {s[0] for s in specs})
        self.assertEqual(len({c["pid"] for c in reads}), 1, "all 5 due pending receipts must be queried in ONE subprocess")

        # 兼容接口验证
        self.assertEqual(mainlane.query_delivery(hid["p-settle-1"])["reply"], "批量回复1")
        self.assertIsNone(mainlane.query_delivery(unknown_hid))
        batch = mainlane.query_deliveries([hid["p-settle-1"], hid["p-settle-2"], unknown_hid])
        self.assertEqual(batch[hid["p-settle-1"]]["reply"], "批量回复1")
        self.assertEqual(batch[hid["p-settle-2"]]["reply"], "批量回复2")
        self.assertIsNone(batch.get(unknown_hid))
        pq = self.run_script(SCRIPTS / "deliver_botchat.py", "--home", str(self.home), "query",
                             "--id", hid["p-settle-1"], "--id", hid["p-settle-2"])
        self.assertEqual(pq.returncode, 0, pq.stderr)
        obj = json.loads(pq.stdout.strip().splitlines()[-1])
        self.assertTrue(obj["ok"] and set(obj["receipts"]) == {hid["p-settle-1"], hid["p-settle-2"]})

    # ---- 4. setup --dm-target push 不误开旧 push ----
    def test_04_setup_dm_target_push_keeps_bot_chat_deliver_via(self):
        r1 = self.run_json("setup", "--dm-target", "push")
        self.assertEqual(r1["deliver_via"], "bot_chat")
        self.assertEqual(r1["settings"]["deliver_via"], "bot_chat")
        on_disk = json.loads(board.settings_path().read_text(encoding="utf-8"))
        self.assertEqual(on_disk["deliver_via"], "bot_chat")

        r2 = self.run_json("setup", "--deliver-via", "push")
        self.assertEqual(r2["deliver_via"], "push")

        # 模拟 v1.0 原样 settings.json（只有 dm_target=push 无 deliver_via）再 setup --dm-target push
        board.settings_path().write_text(json.dumps({"dm_target": "push"}), encoding="utf-8")
        r3 = self.run_json("setup", "--dm-target", "push")
        self.assertEqual(r3["deliver_via"], "bot_chat")
        doc = self.run_json("doctor")
        self.assertEqual(doc["deliver_via"], "bot_chat")

    # ---- 5. 真实 Git Bash 下 CLI 字符串验证 ----
    def test_05_real_git_bash_followups_cli_and_utf8(self):
        bash = find_git_bash()
        self.assertIsNotNone(bash, "PortableGit bash.exe not found in PATH")

        pdir = Path(self.home) / "plugins" / "hermes-autonomous"
        shutil.copytree(SCRIPTS, pdir / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "prompts", pdir / "prompts")
        sdir = Path(self.home) / "scripts"
        sdir.mkdir(parents=True, exist_ok=True)
        wrapper = sdir / "followup-digest.py"
        shutil.copy(CRON / "followup-digest.py", wrapper)

        env = os.environ.copy()
        env.update({
            "HERMES_HOME": str(self.home),
            "AUTONOMY_HERMES_PYTHON": sys.executable,
            "HERMES_AGENT_SRC": str(self.agent_src),
            "AUTONOMY_NOW": repr(self.t0),
            "AUTONOMY_HERMES_BIN": "/bin/false",
            "PYTHONIOENCODING": "utf-8",
        })
        wp = subprocess.run([sys.executable, str(wrapper)], capture_output=True, text=True,
                            encoding="utf-8", timeout=60, env=env)
        self.assertEqual(wp.returncode, 0, wp.stderr)
        first_line = wp.stdout.splitlines()[0]
        d = json.loads(first_line)
        m = re.search(r"^FOLLOWUPS_CLI = (.+)$", wp.stdout, re.M)
        self.assertIsNotNone(m, wp.stdout[-500:])
        cli = m.group(1).strip()
        self.assertNotIn("\\", cli, f"FOLLOWUPS_CLI must use posix slashes for bash: {cli}")
        self.assertIn("python3 \"", cli)
        self.assertIn((pdir / "scripts" / "followups.py").as_posix(), cli)
        self.assertIn((pdir / "scripts" / "followups.py").as_posix(), d["usage"]["send_example"])

        def bash_run(cmd):
            r = subprocess.run([bash, "-c", cmd], capture_output=True, text=True,
                               encoding="utf-8", timeout=60, env=env)
            self.assertEqual(r.returncode, 0, f"bash cmd failed rc={r.returncode}\ncmd={cmd}\nout={r.stdout}\nerr={r.stderr}")
            return json.loads(r.stdout.strip().splitlines()[-1])

        # echo 单引号包裹含中文、双引号、\n 的合法 JSON
        payload = {"decisions": [], "add": [{
            "why": "care", "contract": "echo",
            "subject": '维生素"续购"\n跟进',
            "quote": '他说："还没买呢"\n让我提醒他',
            "revisit_at": "+4h",
        }]}
        jstr = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("'", jstr)
        ap = bash_run(f"echo '{jstr}' | {cli} apply")
        self.assertTrue(ap["ok"], ap)
        self.assertEqual(len(ap["applied"]["added"]), 1)
        fid = ap["applied"]["added"][0]
        conn = self.followups_conn()
        row = conn.execute("SELECT subject, quote FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual(row["subject"], '维生素"续购"\n跟进')
        self.assertEqual(row["quote"], '他说："还没买呢"\n让我提醒他')
        conn.close()

        # send_example 改好真实 id 原样在 bash 里执行
        send_cmd = d["usage"]["send_example"].replace("--ids 80", f"--ids {fid}")
        self.assertIn("--next 4h", send_cmd)
        s = bash_run(send_cmd)
        self.assertTrue(s["ok"] and s["via"] == "bot_chat", s)
        expected_intent = "问他维生素吃了没，每天 1 粒；语气随口一问别催"
        msgs = [c["message"] for c in self.bot_deliver_calls()]
        self.assertTrue(any(expected_intent in text for text in msgs), msgs)

    # ---- 6. tune_cron.py 子进程契约与 HERMES_HOME ----
    def test_06_tune_cron_contract_hermes_home_and_missing_job(self):
        src = self.tmp / "fake_hermes_src_tune"
        (src / "cron").mkdir(parents=True)
        (src / "cron" / "__init__.py").write_text("", encoding="utf-8")
        store = self.tmp / "jobs_store.json"
        store.write_text(json.dumps({"job_test_main": {"id": "job_test_main", "enabled_toolsets": None}}), encoding="utf-8")
        logf = self.tmp / "update_calls.jsonl"
        (src / "cron" / "jobs.py").write_text(
            "import json, os\n"
            f"print('NOISY_IMPORT_FROM_CRON_JOBS')\n"
            "assert os.environ.get('HERMES_HOME'), 'HERMES_HOME must be set before import cron.jobs'\n"
            "def update_job(job_id, updates):\n"
            f"    print('NOISY_UPDATE_FROM_CRON_JOBS')\n"
            f"    log = {str(logf)!r}\n"
            "    with open(log, 'a', encoding='utf-8') as f:\n"
            "        f.write(json.dumps({'job_id': job_id, 'updates': updates, 'home': os.environ.get('HERMES_HOME')}) + '\\n')\n"
            f"    data = json.loads(open({str(store)!r}, encoding='utf-8').read())\n"
            "    if job_id not in data:\n"
            "        raise KeyError(job_id)\n"
            "    data[job_id].update(updates)\n"
            f"    open({str(store)!r}, 'w', encoding='utf-8').write(json.dumps(data))\n"
            "    return data[job_id]\n",
            encoding="utf-8")
        custom_home = str(self.tmp / "custom_hermes_home")
        env = {"HERMES_AGENT_SRC": str(src), "HERMES_HOME": custom_home}

        pdry = self.run_script(TUNE_PY, "--job-id", "job_test_main", "--dry-run", env_extra=env)
        self.assertEqual(pdry.returncode, 0, pdry.stderr)
        self.assertTrue(json.loads(pdry.stdout.strip().splitlines()[-1])["dry_run"])
        self.assertFalse(logf.exists(), "--dry-run must not call update_job")

        pbad = self.run_script(TUNE_PY, "--job-id", "missing-job-xyz", env_extra=env)
        self.assertNotEqual(pbad.returncode, 0, pbad.stdout)
        self.assertFalse(json.loads(pbad.stdout.strip().splitlines()[-1])["ok"])

        pok = self.run_script(TUNE_PY, "--job-id", "job_test_main", env_extra=env)
        self.assertEqual(pok.returncode, 0, pok.stderr + pok.stdout)
        self.assertEqual(len(pok.stdout.strip().splitlines()), 1, f"stdout must be clean single JSON: {pok.stdout!r}")
        obj = json.loads(pok.stdout.strip())
        self.assertTrue(obj["ok"] and obj["enabled_toolsets"] == ["terminal", "web"])
        calls = [json.loads(l) for l in logf.read_text(encoding="utf-8").splitlines() if l.strip()]
        # 第一次 missing-job 也调用了 update_job 但抛 KeyError；显式指定 job 时调用参数完全正确
        ok_calls = [c for c in calls if c["job_id"] == "job_test_main"]
        self.assertEqual(len(ok_calls), 1)
        self.assertEqual(ok_calls[0]["updates"], {"enabled_toolsets": ["terminal", "web"]})
        self.assertEqual(ok_calls[0]["home"], custom_home)

    # ---- 7. 黑盒场景闭环（全部真实 CLI 子进程） ----
    def _setup_cron_echo(self, tag):
        t_fire = iso_ts("2026-12-25T16:00:00+08:00")
        self.set_now(t_fire)
        self.add_cron_fire(f"fire-{tag}", "健身训练", "四点到了，该锻炼了，练完说一声", t_fire)
        d = self.run_json("digest")
        fire_ids = [c["fire_id"] for c in d["cron_fires"]]
        self.assertIn(f"fire-{tag}", fire_ids)
        t_apply = t_fire + 120
        self.set_now(t_apply)
        r = self.run_json("apply", input_text=json.dumps({
            "add": [{"why": "care", "contract": "echo", "subject": "下午训练回音",
                     "fire_id": f"fire-{tag}", "revisit_at": "+1h"}],
            "decisions": [], "notes": [],
        }, ensure_ascii=False))
        self.assertTrue(r["ok"] and r["applied"]["added"], r)
        fid = r["applied"]["added"][0]
        return fid, t_apply

    def test_07_blackbox_fire_echo_closed_after_single_followup(self):
        self.add_job("j-gym-bb1", "健身训练")
        self.set_bot_mode("settled", reply="刚练完腿，随口问问他吃了啥")
        fid, t_apply = self._setup_cron_echo("bb1")

        conn = self.followups_conn()
        row0 = conn.execute("SELECT sends, revisit_at, sent_at FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual(row0["sends"], 1)
        self.assertAlmostEqual(row0["revisit_at"], t_apply + 3600, delta=2)
        self.assertIsNotNone(row0["sent_at"])
        self.assertIn("fire-bb1", {r[0] for r in conn.execute("SELECT fire_id FROM seen_fires").fetchall()})
        conn.close()

        # 到点 send（settled 带 reply）-> sends=2 且立即 closed
        t_send = t_apply + 3600
        self.set_now(t_send)
        s = self.run_json("send", "--ids", str(fid), "--next", "4h", "--text", "问他下午练了没")
        self.assertTrue(s["ok"] and s["settled"], s)
        self.assertIn(fid, s["closed"])
        conn = self.followups_conn()
        row1 = conn.execute("SELECT status, outcome, sends FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual((row1["status"], row1["outcome"], row1["sends"]), ("closed", "max_checks", 2))
        conn.close()

        # 再推 2 小时：wake.py 子进程返回 quiet
        self.set_now(t_send + 7200)
        w = self.run_script(WAKE_PY)
        self.assertEqual(w.stdout.strip(), "quiet", w.stdout)

    def test_08_blackbox_fire_main_silent_then_success_counts_once(self):
        self.add_job("j-gym-bb2", "健身训练")
        fid, t_apply = self._setup_cron_echo("bb2")

        self.set_bot_mode("silent")
        t1 = t_apply + 3600
        self.set_now(t1)
        s1 = self.run_json("send", "--ids", str(fid), "--next", "4h", "--text", "问他下午练了没", check=False)
        self.assertFalse(s1["ok"] and s1.get("via") == "push", s1)
        self.assertEqual(s1.get("refused"), "main_silent", s1)
        conn = self.followups_conn()
        row1 = conn.execute("SELECT sends, revisit_at, status FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual((row1["sends"], row1["status"]), (1, "active"))
        self.assertAlmostEqual(row1["revisit_at"], t1 + 3600, delta=5)
        self.assertIsNone(board.kv_get(conn, "last_send"))
        conn.close()

        # 30 分钟内不再 due（wake 也不会因它叫醒）
        t_mid = t1 + 1800
        self.set_now(t_mid)
        w_mid = self.run_script(WAKE_PY).stdout.strip()
        self.assertEqual(w_mid, "quiet", w_mid)
        dm = self.run_json("digest")
        item_mid = next(x for x in dm["followups"] if x["id"] == fid)
        self.assertFalse(item_mid["due"])

        # 1 小时后再次 send 成功：sends 只真实加了 1 次（1 初始 + 1 追问 = 2）并关闭
        t2 = t1 + 3700
        self.set_now(t2)
        self.set_bot_mode("settled", reply="刚看到消息，下午那节练啦")
        s2 = self.run_json("send", "--ids", str(fid), "--next", "4h", "--text", "再问下午练了没")
        self.assertTrue(s2["ok"], s2)
        conn = self.followups_conn()
        row2 = conn.execute("SELECT status, sends FROM followups WHERE id=?", (fid,)).fetchone()
        self.assertEqual((row2["status"], row2["sends"]), ("closed", 2))
        n_send_ev = 0
        for e in conn.execute("SELECT detail FROM events WHERE kind='send'").fetchall():
            if fid in (json.loads(e[0]).get("ids") or []):
                n_send_ev += 1
        self.assertEqual(n_send_ev, 1, "插件只真实成功追问了 1 次")
        conn.close()
        self.set_now(t2 + 2 * 3600)
        self.assertEqual(self.run_script(WAKE_PY).stdout.strip(), "quiet")

    def test_09_blackbox_model_crash_three_rounds_backoff_readonly_wake(self):
        self.update_settings(chat_jitter_minutes=0)
        r = self.run_json("apply", input_text=json.dumps({
            "add": [{"why": "care", "contract": "echo", "subject": "崩溃测试到期项", "revisit_at": "now"}]
        }, ensure_ascii=False))
        fid = r["applied"]["added"][0]
        t_base = (int(self.t0) // 1800) * 1800 + 30.0  # 桶内 13:00:30
        self.set_now(t_base)
        self.run_json("digest")

        db_file = board.db_path()
        outs = []
        # 模拟 3 轮模型崩溃：wake -> digest -> 不 apply / send
        for dt_s in (0, 300, 900):
            ts = t_base + dt_s
            self.set_now(ts)
            before = hashlib.sha256(db_file.read_bytes()).hexdigest()
            w = self.run_script(WAKE_PY, env_extra={"AUTONOMY_NOW": repr(ts)})
            after = hashlib.sha256(db_file.read_bytes()).hexdigest()
            self.assertEqual(before, after, "wake.py must be 100% read-only on DB file bytes")
            outs.append(w.stdout.strip())
        self.assertTrue(outs[0].startswith("work "), outs)
        self.assertEqual(outs[0], outs[1])
        self.assertEqual(outs[1], outs[2])

        # 跨 30 分钟桶必变
        t_next_bucket = t_base + 1800
        w_cross = self.run_script(WAKE_PY, env_extra={"AUTONOMY_NOW": repr(t_next_bucket)}).stdout.strip()
        self.assertNotEqual(w_cross, outs[0])
        self.assertNotEqual(w_cross.split()[-1], outs[0].split()[-1])

        # 第 4 次正常 apply 处理闭环后 wake 变 quiet
        self.set_now(t_next_bucket + 60)
        self.run_json("digest")
        self.run_json("apply", input_text=json.dumps({
            "decisions": [{"id": fid, "action": "close", "outcome": "accepted"}]
        }))
        self.set_now(t_next_bucket + 120)
        w_after = self.run_script(WAKE_PY, env_extra={"AUTONOMY_NOW": repr(t_next_bucket + 120)}).stdout.strip()
        self.assertEqual(w_after, "quiet", w_after)
