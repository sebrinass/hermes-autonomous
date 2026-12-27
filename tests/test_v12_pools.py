"""v1.2 兴趣轮盘、出门见闻池/周上限、share 2 天过期、origin/share_kind 迁移。"""
import datetime as dt
import hashlib
import json
import os
import sqlite3
import sys

try:
    from helpers import ROOT, SCRIPTS, TZ, TestEnv, iso_ts
except ImportError:
    from tests.helpers import ROOT, SCRIPTS, TZ, TestEnv, iso_ts

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import board  # noqa: E402
from gates import outing_day_plan  # noqa: E402


class TestV12Pools(TestEnv):
    def _find_outing_window(self, settings, start="2026-12-24"):
        d0 = dt.date.fromisoformat(start)
        for i in range(60):
            ds = (d0 + dt.timedelta(days=i)).isoformat()
            plan = outing_day_plan(ds, settings)
            if plan:
                wid, ts = plan[0]
                return wid, ts
        raise AssertionError("no outing window found")

    def test_interests_cli_setup_plugin_and_limits(self):
        r = self.run_json("setup", "--interests", "天文, 摄影、音乐")
        self.assertEqual(r["interests"], ["天文", "摄影", "音乐"])
        self.assertEqual(self.run_json("interests", "list")["interests"], ["天文", "摄影", "音乐"])
        self.assertEqual(self.run_json("interests", "add", "摄影")["interests"], ["天文", "摄影", "音乐"])
        self.assertEqual(self.run_json("interests", "add", "游戏")["interests"], ["天文", "摄影", "音乐", "游戏"])
        r_rm = self.run_json("interests", "remove", "摄")  # 唯一子串命中“摄影”
        self.assertEqual(r_rm["interests"], ["天文", "音乐", "游戏"])
        self.run_json("interests", "add", "摄影与影像")
        r_exact = self.run_json("interests", "remove", "摄影与影像")
        self.assertEqual(r_exact["interests"], ["天文", "音乐", "游戏"])

        p_empty = self.run_cli("interests", "add")
        self.assertEqual(p_empty.returncode, 1)
        self.assertFalse(json.loads(p_empty.stdout)["ok"])
        p_miss = self.run_cli("interests", "remove", "不存在的词")
        self.assertNotEqual(p_miss.returncode, 0)
        miss = json.loads(p_miss.stdout)
        self.assertFalse(miss["ok"])
        self.assertEqual(miss["error"], "not found")
        self.assertIn("interests", miss)

        # 子串命中多个：不唯一 -> not found
        self.run_json("setup", "--interests", "天文与航天,音乐与乐器")
        p_amb = self.run_cli("interests", "remove", "与")
        self.assertEqual(p_amb.returncode, 1)
        self.assertEqual(json.loads(p_amb.stdout)["error"], "not found")

        # 最多 20
        many = ",".join(f"兴趣{i}" for i in range(25))
        r_many = self.run_json("setup", "--interests", many)
        self.assertEqual(len(r_many["interests"]), 20)
        r_add = self.run_json("interests", "add", "额外")
        self.assertEqual(len(r_add["interests"]), 20)
        self.assertNotIn("额外", r_add["interests"])

        # setup 数值 clamp 与布尔开关
        self.run_json("setup", "--daily-chat-max", "9", "--outing-pool-max", "4", "--chat-min-gap-minutes", "30",
                      "--chat-jitter-minutes", "12", "--chat-ping-idle-hours", "3", "--no-chat-ping")
        raw = json.loads(board.settings_path().read_text(encoding="utf-8"))
        self.assertEqual(raw["daily_chat_max"], 2)
        self.assertEqual(raw["outing_pool_max"], 4)
        self.assertEqual(raw["chat_min_gap_minutes"], 30.0)
        self.assertEqual(raw["chat_jitter_minutes"], 12.0)
        self.assertEqual(raw["chat_ping_idle_hours"], 3.0)
        self.assertIs(raw["chat_ping"], False)
        self.run_json("setup", "--daily-chat-max", "-3", "--chat-ping")
        raw2 = json.loads(board.settings_path().read_text(encoding="utf-8"))
        self.assertEqual(raw2["daily_chat_max"], 0)
        self.assertIs(raw2["chat_ping"], True)

        # /followups interests add 天文 经插件命令转发到 CLI
        import importlib.util
        spec = importlib.util.spec_from_file_location("ha_init_v12", ROOT / "__init__.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        calls = {}

        class Ctx:
            def register_command(self, name, handler, **kw):
                calls["handler"] = handler

            def register_tool(self, **kw):
                pass

        mod.register(Ctx())
        old_uid = os.environ.pop("HERMES_SESSION_USER_ID", None)
        try:
            out = calls["handler"]("interests reset")
            self.assertEqual(json.loads(out.splitlines()[-1])["ok"], True)
            out = calls["handler"]("interests add 天文")
        finally:
            if old_uid is not None:
                os.environ["HERMES_SESSION_USER_ID"] = old_uid
        self.assertEqual(json.loads(out.splitlines()[-1])["ok"], True)
        self.assertIn("天文", self.run_json("interests", "list")["interests"])
        self.run_json("interests", "reset")
        self.assertEqual(self.run_json("interests", "list")["interests"], board.DEFAULT_INTERESTS)

    def test_focus_recent_weekly_from_outing_digest(self):
        self.update_settings(outing=True, outing_salt="v12-focus-salt", chat_ping=False,
                             chat_jitter_minutes=0, reminder_echo=False,
                             interests=["天文与航天", "摄影与影像", "游戏与二次元"])
        s = board.load_settings()
        wid, wts = self._find_outing_window(s)
        now = wts + 60
        self.set_now(now)
        conn = board.connect()

        def add_share(subject, created, sent=None, status="closed", kind="other"):
            conn.execute(
                "INSERT INTO followups (key, why, contract, subject, revisit_at, status, outcome, created_at, sent_at, last_sent_at, expires_at, source, origin, share_kind) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"k-{subject}", "share", "notice", subject, now + 3600, status,
                 "sent_once" if sent is not None else None, created, sent, sent, now + 86400,
                 "chat", "chat", kind))
        for i in range(1, 7):
            add_share(f"S{i}", now - 5000, sent=now - 1000 + i * 100)
        add_share("ACTIVE_UNSENT", now - 100, sent=None, status="active")
        add_share("repo-1", now - 2 * 86400, sent=None, status="active", kind="repo")
        add_share("repo-old", now - 8 * 86400, sent=None, status="active", kind="repo")
        add_share("video-1", now - 1 * 86400, sent=None, status="active", kind="video")
        add_share("video-2", now - 3 * 86400, sent=None, status="active", kind="video")
        add_share("video-old", now - 9 * 86400, sent=None, status="active", kind="video")
        add_share("news-1", now - 2 * 86400, sent=None, status="active", kind="news")
        conn.commit()
        conn.close()

        d = self.inproc_digest(now=now)
        outing = d["outing"]
        self.assertTrue(outing["go"])
        self.assertEqual(outing["window_id"], wid)
        ints = ["天文与航天", "摄影与影像", "游戏与二次元"]
        idx = int(hashlib.sha256(f"v12-focus-salt:{wid}:focus".encode("utf-8")).hexdigest()[:8], 16) % len(ints)
        self.assertEqual(outing["focus"], ints[idx])
        self.assertEqual(outing["recent"], ["S6", "S5", "S4", "S3", "S2"])
        self.assertEqual(outing["weekly"], {"repo_used": 1, "repo_max": 1, "video_used": 2, "video_max": 2})

        # 同一窗口重置消耗后重新计算，focus 仍然确定性一致
        conn = board.connect()
        board.kv_set(conn, "consumed_windows", "{}")
        conn.commit()
        conn.close()
        d2 = self.inproc_digest(now=now)
        self.assertEqual(d2["outing"]["window_id"], wid)
        self.assertEqual(d2["outing"]["focus"], outing["focus"])

    def test_outing_pool_evicts_oldest_only_for_outing_items(self):
        self.update_settings(outing_pool_max=2, chat_jitter_minutes=0, chat_min_gap_minutes=0,
                             cooldown_minutes=0, chat_ping=False, reminder_echo=False, outing=False,
                             daily_chat_max=2)
        r1 = self.inproc_apply({"add": [{"why": "share", "contract": "notice", "origin": "outing",
                                         "share_kind": "news", "subject": "见闻A", "revisit_at": "+1d"}]})
        id_a = r1["applied"]["added"][0]
        self.assertEqual(r1["applied"]["evicted"], [])
        r2 = self.inproc_apply({"add": [{"why": "share", "contract": "notice", "origin": "outing",
                                         "share_kind": "news", "subject": "见闻B", "revisit_at": "+1d"}]})
        id_b = r2["applied"]["added"][0]
        self.assertEqual(r2["applied"]["evicted"], [])
        conn = self.followups_conn()
        row_a = conn.execute("SELECT origin, source, share_kind, status FROM followups WHERE id=?", (id_a,)).fetchone()
        self.assertEqual((row_a["origin"], row_a["source"], row_a["share_kind"], row_a["status"]), ("outing", "outing", "news", "active"))
        conn.close()

        r3 = self.inproc_apply({"add": [{"why": "share", "contract": "notice", "origin": "outing",
                                         "share_kind": "news", "subject": "见闻C", "revisit_at": "+1d"}]})
        id_c = r3["applied"]["added"][0]
        self.assertEqual(r3["applied"]["evicted"], [id_a])
        conn = self.followups_conn()
        ra = conn.execute("SELECT status, outcome FROM followups WHERE id=?", (id_a,)).fetchone()
        self.assertEqual((ra["status"], ra["outcome"]), ("closed", "evicted"))
        active = [r[0] for r in conn.execute("SELECT id FROM followups WHERE status='active' AND origin='outing' ORDER BY id").fetchall()]
        self.assertEqual(active, [id_b, id_c])
        ev = [json.loads(x[0]) for x in conn.execute("SELECT detail FROM events WHERE kind='evict'").fetchall()]
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0], {"ids": [id_a], "new_subject": "见闻C"})
        conn.close()

        r4 = self.inproc_apply({"add": [{"why": "share", "contract": "notice", "origin": "outing",
                                         "share_kind": "news", "subject": "见闻D", "revisit_at": "+1d"}]})
        self.assertEqual(r4["applied"]["evicted"], [id_b])
        # chat/curiosity 以及非法 origin 不占 outing 池、也不触发淘汰
        r_care = self.inproc_apply({"add": [{"why": "care", "contract": "echo", "subject": "聊天关心", "revisit_at": "+1d"}]})
        self.assertEqual(r_care["applied"]["evicted"], [])
        r_chat = self.inproc_apply({"add": [{"why": "curiosity", "contract": "notice", "subject": "日常好奇",
                                             "revisit_at": "+1d", "source": "outing"}]})
        self.assertEqual(r_chat["applied"]["evicted"], [])
        conn = self.followups_conn()
        chat_id = r_chat["applied"]["added"][0]
        rc = conn.execute("SELECT origin, source FROM followups WHERE id=?", (chat_id,)).fetchone()
        self.assertEqual((rc["origin"], rc["source"]), ("chat", "chat"))
        n_out = conn.execute("SELECT COUNT(*) FROM followups WHERE status='active' AND origin='outing'").fetchone()[0]
        self.assertEqual(n_out, 2)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM followups WHERE status='active'").fetchone()[0], 4)
        conn.close()

    def test_share_expiry_and_weekly_caps(self):
        self.update_settings(chat_jitter_minutes=0)
        sid = self.add_via_apply(why="share", contract="notice", subject="repo1", revisit_at="+1d", share_kind="repo")
        cid = self.add_via_apply(why="curiosity", contract="notice", subject="好奇", revisit_at="+1d")
        care_id = self.add_via_apply(why="care", contract="echo", subject="关心", revisit_at="+1d")
        conn = self.followups_conn()
        r_share = conn.execute("SELECT * FROM followups WHERE id=?", (sid,)).fetchone()
        self.assertEqual(r_share["share_kind"], "repo")
        self.assertEqual(r_share["origin"], "chat")
        self.assertAlmostEqual(r_share["expires_at"] - r_share["revisit_at"], 2 * 86400, delta=1)
        self.assertAlmostEqual(conn.execute("SELECT expires_at - revisit_at FROM followups WHERE id=?", (cid,)).fetchone()[0], 3 * 86400, delta=1)
        self.assertAlmostEqual(conn.execute("SELECT expires_at - revisit_at FROM followups WHERE id=?", (care_id,)).fetchone()[0], 7 * 86400, delta=1)
        conn.close()

        res = self.inproc_apply({"add": [
            {"why": "share", "contract": "notice", "subject": "repo2", "revisit_at": "+1d", "share_kind": "repo"},
            {"why": "share", "contract": "notice", "subject": "video1", "revisit_at": "+1d", "share_kind": "video"},
            {"why": "share", "contract": "notice", "subject": "video2", "revisit_at": "+1d", "share_kind": "video"},
            {"why": "share", "contract": "notice", "subject": "video3", "revisit_at": "+1d", "share_kind": "video"},
            {"why": "share", "contract": "notice", "subject": "news1", "revisit_at": "+1d", "share_kind": "news"},
            {"why": "share", "contract": "notice", "subject": "badkind", "revisit_at": "+1d", "share_kind": "bogus"},
        ]})
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["applied"]["added"]), 4)  # video1, video2, news1, badkind
        self.assertIn({"where": "add", "index": 0, "reason": "weekly_cap", "kind": "repo"}, res["skipped"])
        self.assertIn({"where": "add", "index": 3, "reason": "weekly_cap", "kind": "video"}, res["skipped"])
        conn = self.followups_conn()
        self.assertEqual(conn.execute("SELECT share_kind FROM followups WHERE subject='badkind'").fetchone()[0], "other")
        # 关闭后仍计周上限（所有状态都算）
        self.inproc_apply({"decisions": [{"id": sid, "action": "close", "outcome": "accepted"}]})
        res2 = self.inproc_apply({"add": [{"why": "share", "contract": "notice", "subject": "repo3",
                                           "revisit_at": "+1d", "share_kind": "repo"}]})
        self.assertEqual(res2["applied"]["added"], [])
        self.assertEqual(res2["skipped"], [{"where": "add", "index": 0, "reason": "weekly_cap", "kind": "repo"}])
        conn.close()

    def test_migration_adds_and_backfills_origin_and_share_kind(self):
        p = board.db_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(str(p))
        c.executescript("""
        CREATE TABLE followups (
            id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, why TEXT,
            contract TEXT DEFAULT 'notice', subject TEXT, quote TEXT, hint TEXT,
            revisit_at REAL, status TEXT DEFAULT 'active', outcome TEXT, created_at REAL,
            sent_at REAL, last_sent_at REAL, sent_msg_id TEXT, sent_text TEXT,
            sends INTEGER DEFAULT 0, expires_at REAL, source TEXT DEFAULT 'chat', source_ref TEXT
        );
        """)
        exp = self.t0 + 86400
        rows = [
            ("k1", "care", "echo", "cron直接", self.t0, exp, "cron", None),
            ("k2", "care", "echo", "cronref", self.t0, exp, "chat", "cronfire:abc"),
            ("k3", "curiosity", "notice", "普通聊天", self.t0, exp, "chat", None),
            ("k4", "utility", "notice", "api", self.t0, exp, "api", "cronfire:def"),
        ]
        for key, why, contract, subject, rev, exp2, src, ref in rows:
            c.execute("INSERT INTO followups (key, why, contract, subject, revisit_at, status, created_at, expires_at, source, source_ref) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (key, why, contract, subject, rev, "active", self.t0, exp2, src, ref))
        c.commit()
        c.close()
        conn = board.connect()
        cols = {r[1] for r in conn.execute("PRAGMA table_info(followups)").fetchall()}
        self.assertIn("origin", cols)
        self.assertIn("share_kind", cols)
        got = {r["key"]: (r["origin"], r["share_kind"]) for r in conn.execute("SELECT * FROM followups").fetchall()}
        self.assertEqual(got, {"k1": ("cron", None), "k2": ("cron", None), "k3": ("chat", None), "k4": ("cron", None)})
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM followups").fetchone()[0], 4)
        conn.close()
        # 幂等：再次 connect 不破坏
        c2 = board.connect()
        board.init_db(c2)
        c2.close()
        conn = self.followups_conn()
        self.assertEqual({r["key"]: r["origin"] for r in conn.execute("SELECT key, origin FROM followups").fetchall()},
                         {"k1": "cron", "k2": "cron", "k3": "chat", "k4": "cron"})
        conn.close()
