"""真实数据只读副本回放（通过 HA_FIXTURE_DIR 指定 fixture 目录；未设置则 skip）。"""
import datetime as dt
import os
import shutil
import sqlite3

try:
    from helpers import TZ, TestEnv, iso_ts
except ImportError:
    from tests.helpers import TZ, TestEnv, iso_ts


class TestLiveFixture(TestEnv):
    def setUp(self):
        super().setUp()
        src = os.environ.get("HA_FIXTURE_DIR")
        if not src or not os.path.isdir(src):
            self.skipTest("HA_FIXTURE_DIR not set")
        self.src = src
        data = self.home / "plugin-data" / "hermes-autonomous"
        data.mkdir(parents=True, exist_ok=True)
        shutil.copy2(os.path.join(src, "followups.db"), data / "followups.db")
        shutil.copy2(os.path.join(src, "settings.json"), data / "settings.json")
        shutil.copy2(os.path.join(src, "state.db"), self.db_file)
        shutil.copy2(os.path.join(src, "jobs.json"), self.home / "cron" / "jobs.json")

    def test_fixture_migration_and_replay(self):
        data = self.home / "plugin-data" / "hermes-autonomous"
        raw = sqlite3.connect(str(data / "followups.db"))
        n_before = raw.execute("SELECT count(*) FROM followups").fetchone()[0]
        n_active_cur = raw.execute("SELECT count(*) FROM followups WHERE status='active' AND why='curiosity'").fetchone()[0]
        raw.close()
        self.assertGreater(n_before, 50)

        self.run_json("setup", "--dm-target", "push")
        conn = self.followups_conn()
        cols = {r[1] for r in conn.execute("PRAGMA table_info(followups)").fetchall()}
        for c in ("contract", "last_sent_at", "expires_at", "source", "source_ref"):
            self.assertIn(c, cols)
        n_after = conn.execute("SELECT count(*) FROM followups").fetchone()[0]
        self.assertEqual(n_before, n_after)
        # 迁移补 expires_at 与 last_sent_at
        null_exp_active = conn.execute("SELECT count(*) FROM followups WHERE status='active' AND expires_at IS NULL AND revisit_at IS NOT NULL").fetchone()[0]
        self.assertEqual(null_exp_active, 0)
        conn.close()

        # 12-16 晚间 weixin 与 qqbot 窗口
        self.set_now(iso_ts("2026-12-16T20:00:00+08:00"))
        d1 = self.run_json("digest", "--hours", "4")
        srcs1 = {m["src"] for m in d1["messages"]}
        self.assertIn("weixin", srcs1)
        self.assertIn("qqbot", srcs1)
        all_text1 = "\n".join(m["text"] for m in d1["messages"])
        self.assertTrue(all_text1.strip(), "expected non-empty cleaned text in fixture window")
        self.assertNotIn("Gateway message origin", all_text1)
        self.assertNotIn("[OUT-OF-BAND", all_text1)
        # 没被类别隐藏：旧活跃 curiosity 正常可见（未被迁移过期批量误关时）
        active_ids = {x["id"] for x in d1["followups"]}
        self.assertTrue(active_ids or n_active_cur == 0)

        # 12-24 13:00：local 最近消息可见；最近一次非插件 fire 在 12-23 21:00（约 16h 前），按 SPEC §8 超 6h 过期返回空
        self.run_json("apply", input_text="{}")
        self.set_now(iso_ts("2026-12-24T13:00:00+08:00"))
        d2 = self.run_json("digest", "--hours", "15")
        srcs2 = {m["src"] for m in d2["messages"]}
        self.assertIn("local", srcs2)
        self.assertEqual(d2["cron_fires"], [], "16h-old cron fire must be cut off by the 6h window")
        names2 = [c["job_name"] for c in d2["cron_fires"]]
        self.assertFalse(any("proactive" in n for n in names2), names2)

        # 双向验证 6h cutoff：只读查临时副本 state.db 找最近的非插件 cron fire
        import json
        from pathlib import Path
        jobs_doc = json.loads(Path(self.home / "cron" / "jobs.json").read_text(encoding="utf-8"))
        jobs_list = jobs_doc.get("jobs", []) if isinstance(jobs_doc, dict) else jobs_doc
        job_names = [str(j["name"]) for j in jobs_list
                     if isinstance(j, dict) and j.get("name")
                     and not str(j["name"]).strip().lower().startswith("proactive")
                     and "followup-digest" not in str(j.get("script") or "")]
        ro = sqlite3.connect(f"file:{Path(self.db_file).as_posix()}?mode=ro", uri=True)
        candidates = ro.execute("""
            SELECT s.id, s.title, MAX(m.timestamp) AS ts
            FROM sessions s JOIN messages m ON m.session_id = s.id
            WHERE s.source = 'cron' AND m.role = 'assistant'
              AND m.content IS NOT NULL AND TRIM(m.content) != ''
              AND m.content != '[SILENT]' AND m.content NOT LIKE '%[CRON_FAILURE]%'
              AND LOWER(COALESCE(s.title, '')) NOT LIKE '%proactive%'
            GROUP BY s.id ORDER BY ts DESC LIMIT 50
        """).fetchall()
        ro.close()
        chosen = None
        for sid, title, ts in candidates:
            title = title or ""
            jn = next((n for n in job_names if title == n or title.startswith(n + " · ")), None)
            if jn:
                chosen = (sid, title, float(ts), jn)
                break
        self.assertIsNotNone(chosen, "no recent non-proactive cron fire matching jobs.json")
        fire_id, title, t_fire, job_name = chosen
        self.assertTrue(title == job_name or title.startswith(job_name + " · "))
        self.assertIn(job_name, job_names)
        self.assertNotIn("proactive", job_name.lower())

        # a) t_fire + 30 分钟（未 apply 标 seen）：cron_fires 非空，含该 job_name / fire_id，不含 proactive
        self.set_now(t_fire + 30 * 60)
        da = self.run_json("digest")
        fmap_a = {c["fire_id"]: c for c in da["cron_fires"]}
        self.assertTrue(da["cron_fires"], "fresh fire at t_fire+30m must be offered")
        self.assertIn(fire_id, fmap_a, (fire_id, list(fmap_a)))
        self.assertEqual(fmap_a[fire_id]["job_name"], job_name)
        self.assertIn(job_name, [c["job_name"] for c in da["cron_fires"]])
        self.assertFalse(any("proactive" in c["job_name"].lower() for c in da["cron_fires"]))

        # b) t_fire + 7 小时（仍未 apply 标 seen）：过气 fire 不再出现在 cron_fires
        self.set_now(t_fire + 7 * 3600)
        db = self.run_json("digest")
        self.assertNotIn(fire_id, [c["fire_id"] for c in db["cron_fires"]])
        self.assertNotIn(job_name, [c["job_name"] for c in db["cron_fires"]])
        conn_seen = self.followups_conn()
        seen = {r[0] for r in conn_seen.execute("SELECT fire_id FROM seen_fires").fetchall()}
        conn_seen.close()
        self.assertNotIn(fire_id, seen, "cutoff must come from 6h age window, not seen_fires marking")

        self.assertEqual(self.run_cli("list").returncode, 0)
        self.assertEqual(self.run_cli("log").returncode, 0)
        self.assertEqual(self.run_json("doctor")["checks"]["state_db_tables_ok"], True)
