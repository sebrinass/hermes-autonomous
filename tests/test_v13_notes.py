"""v1.3 notes 分档：fact/pref、TTL、迁移、apply、CLI 与端到端生命周期。"""
import datetime as dt
import json
import os
import shutil
import sqlite3

try:
    from helpers import TZ, TestEnv
except ImportError:
    from tests.helpers import TZ, TestEnv

import board
import review

DAY = 86400


class TestV13NotesDB(TestEnv):
    def test_migration_adds_kind_column_and_keeps_old_rows(self):
        data = self.home / "plugin-data" / "hermes-autonomous"
        data.mkdir(parents=True, exist_ok=True)
        raw = sqlite3.connect(str(data / "followups.db"))
        raw.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, text TEXT)")
        raw.execute("INSERT INTO notes (ts, text) VALUES (?,?)", (self.t0 - 3600, "旧事实一"))
        raw.execute("INSERT INTO notes (ts, text) VALUES (?,?)", (self.t0 - 1800, "旧事实二"))
        raw.commit()
        raw.close()

        conn = board.connect()
        cols = {r[1] for r in conn.execute("PRAGMA table_info(notes)").fetchall()}
        self.assertIn("kind", cols)
        rows = conn.execute("SELECT ts, text, kind FROM notes ORDER BY id").fetchall()
        self.assertEqual([(r[1], r[2]) for r in rows], [("旧事实一", "fact"), ("旧事实二", "fact")])
        self.assertEqual(rows[0][0], self.t0 - 3600)
        self.assertEqual(rows[1][0], self.t0 - 1800)
        listed = board.list_notes(conn)
        self.assertEqual([(x["text"], x["kind"]) for x in listed], [("旧事实二", "fact"), ("旧事实一", "fact")])
        # 旧行按 fact 进入 recent_notes（MM-DD HH:MM 格式）
        got = board.recent_notes(conn, 12, {"timezone": "Asia/Shanghai"}, self.t0)
        self.assertEqual(len(got), 2)
        self.assertTrue(all("长期偏好" not in x for x in got))
        self.assertTrue(got[0].endswith(" 旧事实一") and got[1].endswith(" 旧事实二"))
        # 迁移后仍可写入 pref，且重复打开幂等
        self.assertTrue(board.add_note(conn, "以后都提前说", self.t0, kind="pref"))
        conn.commit()
        conn.close()
        conn2 = board.connect()
        self.assertEqual(conn2.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 3)
        self.assertEqual(conn2.execute("SELECT kind FROM notes WHERE text='以后都提前说'").fetchone()[0], "pref")
        conn2.close()

    def test_fixture_copy_migration_keeps_old_notes_and_rows(self):
        src = os.environ.get("HA_FIXTURE_DIR")
        if not src or not os.path.isfile(os.path.join(src, "followups.db")):
            self.skipTest("HA_FIXTURE_DIR not set")
        data = self.home / "plugin-data" / "hermes-autonomous"
        data.mkdir(parents=True, exist_ok=True)
        dst = data / "followups.db"
        shutil.copy2(os.path.join(src, "followups.db"), dst)  # 只改临时副本，绝不动 fixture 原件
        raw = sqlite3.connect(str(dst))
        tabs = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        before_fu = raw.execute("SELECT COUNT(*) FROM followups").fetchone()[0]
        self.assertGreater(before_fu, 0)
        legacy_cols = {r[1] for r in raw.execute("PRAGMA table_info(notes)").fetchall()} if "notes" in tabs else set()
        if "notes" not in tabs:
            # 模拟 1.2 旧库：fixture 本身无 notes 表时补建旧结构并写入旧备注
            raw.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, text TEXT)")
            raw.execute("INSERT INTO notes (ts, text) VALUES (?,?)", (self.t0 - 7200, "旧库事实甲"))
            raw.execute("INSERT INTO notes (ts, text) VALUES (?,?)", (self.t0 - 3600, "旧库事实乙"))
            raw.commit()
        legacy_rows = [(r[0], r[1]) for r in raw.execute("SELECT id, text FROM notes ORDER BY id").fetchall()]
        self.assertTrue(legacy_rows)
        raw.close()

        conn = board.connect()
        cols = {r[1] for r in conn.execute("PRAGMA table_info(notes)").fetchall()}
        self.assertIn("kind", cols)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM followups").fetchone()[0], before_fu)
        got = conn.execute("SELECT id, text, kind FROM notes ORDER BY id").fetchall()
        self.assertEqual([(r[0], r[1]) for r in got], legacy_rows)  # 不丢行、id 不变
        if "kind" not in legacy_cols:
            self.assertEqual({r[2] for r in got}, {"fact"})
        self.assertEqual({x["text"] for x in board.list_notes(conn)}, {t for _, t in legacy_rows})
        kept = board.recent_notes(conn, 12, {"timezone": "Asia/Shanghai"}, self.t0)
        for _, text in legacy_rows:
            if text.startswith("旧库事实"):
                self.assertTrue(any(line.endswith(" " + text) and not line.startswith("[") for line in kept), kept)
        self.assertTrue(board.add_note(conn, "迁移后偏好", self.t0, kind="pref"))
        conn.commit()
        conn.close()

        # 重复打开幂等：不重复 ALTER 报错、不丢旧行、followups 行数不变
        conn2 = board.connect()
        self.assertEqual(conn2.execute("SELECT COUNT(*) FROM followups").fetchone()[0], before_fu)
        self.assertEqual(conn2.execute("SELECT COUNT(*) FROM notes").fetchone()[0], len(legacy_rows) + 1)
        kinds = {r[0]: r[1] for r in conn2.execute("SELECT text, kind FROM notes").fetchall()}
        self.assertEqual(kinds.get("迁移后偏好"), "pref")
        for _, text in legacy_rows:
            self.assertIn(text, kinds)
        conn2.close()

    def test_add_note_kinds_normalize_dedupe_and_cap(self):
        conn = board.connect()
        self.assertTrue(board.add_note(conn, "  他今天嗓子有点哑  ", self.t0))
        row = conn.execute("SELECT ts, text, kind FROM notes WHERE text='他今天嗓子有点哑'").fetchone()
        self.assertEqual((row[0], row[2]), (self.t0, "fact"))
        self.assertTrue(board.add_note(conn, "以后都提前一天说", self.t0 + 1, kind="pref"))
        self.assertEqual(conn.execute("SELECT kind FROM notes WHERE text='以后都提前一天说'").fetchone()[0], "pref")
        self.assertFalse(board.add_note(conn, "   ", self.t0))
        self.assertFalse(board.add_note(conn, "", self.t0))
        # 非法 kind 一律归一化为 fact，不报错
        for j, bad in enumerate(("weird", None, "", 123, "preference")):
            self.assertTrue(board.add_note(conn, f"怪档笔记{j}", self.t0, kind=bad))
            self.assertEqual(conn.execute("SELECT kind FROM notes WHERE text=?", (f"怪档笔记{j}",)).fetchone()[0], "fact")

        # 同 kind 同 text 刷新 ts 不新增
        self.assertTrue(board.add_note(conn, "重复事实", self.t0))
        rid = conn.execute("SELECT id FROM notes WHERE text='重复事实'").fetchone()[0]
        self.assertTrue(board.add_note(conn, "重复事实", self.t0 + 500))
        rows = conn.execute("SELECT id, ts, kind FROM notes WHERE text='重复事实'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0][0], rows[0][1], rows[0][2]), (rid, self.t0 + 500, "fact"))
        # 同 text 不同 kind 各自一行，互不影响
        self.assertTrue(board.add_note(conn, "重复事实", self.t0 + 900, kind="pref"))
        pairs = {(r[0], r[1]) for r in conn.execute("SELECT kind, ts FROM notes WHERE text='重复事实'").fetchall()}
        self.assertEqual(pairs, {("fact", self.t0 + 500), ("pref", self.t0 + 900)})

        # 只留最近 200 条
        conn.execute("DELETE FROM notes")
        for i in range(210):
            self.assertTrue(board.add_note(conn, f"批量事实{i:03d}", self.t0 + i))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 200)
        texts = {r[0] for r in conn.execute("SELECT text FROM notes").fetchall()}
        self.assertNotIn("批量事实000", texts)
        self.assertNotIn("批量事实009", texts)
        self.assertIn("批量事实010", texts)
        self.assertIn("批量事实209", texts)
        # list_notes：新的在前，字段齐全
        listed = board.list_notes(conn, limit=3)
        self.assertEqual([x["text"] for x in listed], ["批量事实209", "批量事实208", "批量事实207"])
        self.assertEqual(set(listed[0]), {"id", "ts", "kind", "text"})
        self.assertEqual(listed[0]["ts"], self.t0 + 209)
        self.assertEqual(listed[0]["kind"], "fact")
        self.assertEqual(board.list_notes(conn, limit=0), [])

        # 超长正文截断到 200 字
        conn.execute("DELETE FROM notes")
        self.assertTrue(board.add_note(conn, "长" * 260, self.t0))
        self.assertEqual(len(conn.execute("SELECT text FROM notes").fetchone()[0]), 200)
        conn.commit()
        conn.close()

    def test_recent_notes_ttl_boundaries_formats_and_dirty_settings(self):
        settings = {"timezone": "Asia/Shanghai"}
        conn = board.connect()
        self.assertTrue(board.add_note(conn, "事实条目", self.t0))
        self.assertTrue(board.add_note(conn, "偏好条目", self.t0, kind="pref"))
        conn.commit()
        fmt_fact = dt.datetime.fromtimestamp(self.t0, tz=TZ).strftime("%m-%d %H:%M")
        fmt_day = dt.datetime.fromtimestamp(self.t0, tz=TZ).strftime("%m-%d")
        pref_line = f"[长期偏好·{fmt_day} 记] 偏好条目"
        self.assertEqual(board.recent_notes(conn, 12, settings, self.t0), [f"{fmt_fact} 事实条目", pref_line])
        # fact 14 天边界：正好 14 天保留，第 15 天消失
        self.assertEqual(len(board.recent_notes(conn, 12, settings, self.t0 + 14 * DAY)), 2)
        self.assertEqual(board.recent_notes(conn, 12, settings, self.t0 + 14 * DAY + 1), [pref_line])
        self.assertEqual(board.recent_notes(conn, 12, settings, self.t0 + 15 * DAY), [pref_line])
        # pref 30 天边界：正好 30 天保留，第 31 天消失
        self.assertEqual(board.recent_notes(conn, 12, settings, self.t0 + 30 * DAY), [pref_line])
        self.assertEqual(board.recent_notes(conn, 12, settings, self.t0 + 30 * DAY + 1), [])
        self.assertEqual(board.recent_notes(conn, 12, settings, self.t0 + 31 * DAY), [])

        # settings 脏值回退默认 14/30
        for bad in (0, -1, "abc", None, True, float("nan")):
            fs = {"timezone": "Asia/Shanghai", "notes_fact_days": bad, "notes_pref_days": bad}
            self.assertEqual(len(board.recent_notes(conn, 12, fs, self.t0 + 10 * DAY)), 2, f"dirty {bad!r}")
            self.assertEqual(len(board.recent_notes(conn, 12, fs, self.t0 + 14 * DAY + 1)), 1, f"dirty {bad!r}")
            self.assertEqual(len(board.recent_notes(conn, 12, fs, self.t0 + 30 * DAY + 1)), 0, f"dirty {bad!r}")
        # 合法正数自定义生效
        cs = {"timezone": "Asia/Shanghai", "notes_fact_days": 3, "notes_pref_days": 5}
        self.assertEqual(len(board.recent_notes(conn, 12, cs, self.t0 + 2 * DAY)), 2)
        self.assertEqual(len(board.recent_notes(conn, 12, cs, self.t0 + 4 * DAY)), 1)
        self.assertEqual(board.recent_notes(conn, 12, cs, self.t0 + 5 * DAY + 1), [])

        # kind 为 NULL 的行按 fact 处理
        conn.execute("INSERT INTO notes (ts, text, kind) VALUES (?,?,NULL)", (self.t0 + 60, "无档旧行"))
        conn.commit()
        got = board.recent_notes(conn, 12, settings, self.t0 + 60)
        self.assertEqual(got[-1], f"{dt.datetime.fromtimestamp(self.t0 + 60, tz=TZ).strftime('%m-%d %H:%M')} 无档旧行")
        self.assertEqual(len(board.recent_notes(conn, 12, settings, self.t0 + 60)), 3)

        # 取最近 limit 条且按时间正序
        conn.execute("DELETE FROM notes")
        for i in range(4):
            board.add_note(conn, f"序{i}", self.t0 + i * 60)
        conn.commit()
        got2 = board.recent_notes(conn, 2, settings, self.t0 + 600)
        self.assertEqual(len(got2), 2)
        self.assertTrue(got2[0].endswith(" 序2") and got2[1].endswith(" 序3"))
        self.assertEqual(board.recent_notes(conn, 0, settings, self.t0 + 600), [])

        # now 默认取 board.now_ts()（env 时钟注入）
        board.add_note(conn, "时钟事实", self.t0)
        conn.commit()
        self.set_now(self.t0 + 13 * DAY)
        self.assertIn(f"{fmt_fact} 时钟事实", board.recent_notes(conn, 12, settings))
        self.set_now(self.t0 + 16 * DAY)
        self.assertNotIn(f"{fmt_fact} 时钟事实", board.recent_notes(conn, 12, settings))
        conn.close()


class TestV13NotesApplyDigest(TestEnv):
    def test_apply_notes_strings_objects_bad_items_and_other_fields(self):
        self.update_settings(chat_jitter_minutes=0)
        fid = self.add_via_apply(why="care", contract="echo", subject="待闭环条目", revisit_at="4h")
        res = self.inproc_apply({
            "decisions": [{"id": fid, "action": "close", "outcome": "accepted"}],
            "add": [{"why": "utility", "contract": "notice", "subject": "顺带新增", "revisit_at": "1h"}],
            "notes": ["字符串事实", {"text": "长期偏好条目", "kind": "pref"}, {"text": "对象事实", "kind": "fact"}],
        })
        self.assertTrue(res["ok"], res)
        self.assertIn(fid, res["applied"]["closed"])
        self.assertEqual(len(res["applied"]["added"]), 1)
        self.assertEqual(res["applied"]["notes"], 3)
        self.assertFalse([s for s in res["skipped"] if s.get("where") == "notes"])
        conn = self.followups_conn()
        got = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT text, kind, ts FROM notes").fetchall()}
        self.assertEqual(got["字符串事实"], ("fact", self.t0))
        self.assertEqual(got["长期偏好条目"], ("pref", self.t0))
        self.assertEqual(got["对象事实"], ("fact", self.t0))
        conn.close()

        # 坏项（空串/空对象/缺 text/非 str 非 dict）逐条进 skipped
        bad = self.inproc_apply({"notes": ["", {"text": "   "}, {"kind": "pref"}]})
        self.assertTrue(bad["ok"])
        self.assertEqual([s["index"] for s in bad["skipped"] if s.get("where") == "notes"], [0, 1, 2])
        self.assertEqual(bad["applied"]["notes"], 0)
        bad2 = self.inproc_apply({"notes": [{"text": 123}, ["x"], None]})
        self.assertEqual([s["index"] for s in bad2["skipped"] if s.get("where") == "notes"], [0, 1, 2])
        self.assertEqual(bad2["applied"]["notes"], 0)
        # 怪 kind 归一化为 fact 且不算 skipped
        weird = self.inproc_apply({"notes": [{"text": "怪档偏好", "kind": "forever"}]})
        self.assertEqual(weird["applied"]["notes"], 1)
        self.assertFalse([s for s in weird["skipped"] if s.get("where") == "notes"])

        # 坏项不连累同批 decisions/add
        fid2 = self.add_via_apply(why="care", contract="echo", subject="混合批次条目", revisit_at="4h")
        mixed = self.inproc_apply({
            "decisions": [{"id": fid2, "action": "close", "outcome": "accepted"}],
            "add": [{"why": "utility", "contract": "notice", "subject": "混合新增", "revisit_at": "1h"}],
            "notes": ["好笔记", "", {"text": 5}],
        })
        self.assertTrue(mixed["ok"], mixed)
        self.assertEqual(mixed["applied"]["notes"], 1)
        self.assertIn(fid2, mixed["applied"]["closed"])
        self.assertEqual(len(mixed["applied"]["added"]), 1)
        self.assertEqual(len([s for s in mixed["skipped"] if s.get("where") == "notes"]), 2)

        # 最多只取前 3 条
        over = self.inproc_apply({"notes": ["第四条一", "第四条二", "第四条三", "第四条四"]})
        self.assertEqual(over["applied"]["notes"], 3)
        conn = self.followups_conn()
        kinds = {r[0]: r[1] for r in conn.execute("SELECT text, kind FROM notes").fetchall()}
        self.assertEqual(kinds.get("怪档偏好"), "fact")
        self.assertEqual(kinds.get("好笔记"), "fact")
        self.assertNotIn("", kinds)
        self.assertNotIn("123", kinds)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM notes WHERE text LIKE '第四条%'").fetchone()[0], 3)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM notes WHERE text='第四条四'").fetchone()[0], 0)
        conn.close()

    def test_digest_notes_legend_usage_and_pref_marker(self):
        self.inproc_apply({"notes": ["短期事实条目", {"text": "长期偏好条目", "kind": "pref"}]})
        d = self.inproc_digest()
        self.assertEqual(d["notes_legend"], review.NOTES_LEGEND)
        for kw in ("14", "30", "pref", "fact"):
            self.assertIn(kw, d["notes_legend"])
        self.assertEqual(len(d["notes"]), 2)
        pref_lines = [x for x in d["notes"] if "长期偏好条目" in x]
        fact_lines = [x for x in d["notes"] if "短期事实条目" in x]
        self.assertEqual(len(pref_lines), 1)
        self.assertEqual(len(fact_lines), 1)
        self.assertRegex(pref_lines[0], r"^\[长期偏好·\d{2}-\d{2} 记\] 长期偏好条目$")
        self.assertRegex(fact_lines[0], r"^\d{2}-\d{2} \d{2}:\d{2} 短期事实条目$")
        tpl_notes = d["usage"]["apply_template"]["notes"]
        self.assertTrue(any(isinstance(x, str) and x for x in tpl_notes))
        self.assertTrue(any(isinstance(x, dict) and x.get("kind") == "pref" and x.get("text") for x in tpl_notes))
        # 模板示例照抄进 apply 必须能直接跑通：字符串落 fact、pref 对象落 pref
        from_tpl = self.inproc_apply({"notes": tpl_notes})
        self.assertTrue(from_tpl["ok"], from_tpl)
        self.assertEqual(from_tpl["applied"]["notes"], 2)
        self.assertFalse([s for s in from_tpl["skipped"] if s.get("where") == "notes"])
        conn = self.followups_conn()
        kinds = {r[0]: r[1] for r in conn.execute("SELECT text, kind FROM notes").fetchall()}
        conn.close()
        self.assertEqual(kinds.get(tpl_notes[0]), "fact")
        pref_tpl = next(x for x in tpl_notes if isinstance(x, dict))
        self.assertEqual(kinds.get(pref_tpl["text"]), "pref")


class TestV13NotesCli(TestEnv):
    def test_notes_cli_list_and_delete(self):
        p0 = self.run_cli("notes")
        self.assertEqual(p0.returncode, 0, p0.stderr)
        self.assertIn("无备注", p0.stdout)
        self.inproc_apply({"notes": ["命令行事实", {"text": "命令行偏好", "kind": "pref"}]})
        for argv in (("notes",), ("notes", "list")):
            p = self.run_cli(*argv)
            self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
            self.assertIn("命令行事实", p.stdout)
            self.assertIn("命令行偏好", p.stdout)
            self.assertIn("fact", p.stdout)
            self.assertIn("pref", p.stdout)
            self.assertIn("2026-12-24", p.stdout)
        conn = self.followups_conn()
        ids = {r[0]: r[1] for r in conn.execute("SELECT text, id FROM notes").fetchall()}
        conn.close()
        pdel = self.run_cli("notes", "del", str(ids["命令行事实"]))
        self.assertEqual(pdel.returncode, 0, pdel.stderr + pdel.stdout)
        self.assertIn("ok", pdel.stdout)
        conn = self.followups_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM notes WHERE text='命令行事实'").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 1)
        conn.close()
        pmiss = self.run_cli("notes", "del", "999999")
        self.assertNotEqual(pmiss.returncode, 0)
        self.assertIn("not found", pmiss.stdout)
        # clear-facts 只清 fact，保留 pref
        self.inproc_apply({"notes": ["又一条事实"]})
        pcf = self.run_cli("notes", "clear-facts")
        self.assertEqual(pcf.returncode, 0, pcf.stderr + pcf.stdout)
        conn = self.followups_conn()
        self.assertEqual([(r[0], r[1]) for r in conn.execute("SELECT text, kind FROM notes").fetchall()],
                         [("命令行偏好", "pref")])
        conn.close()

    def test_notes_cli_lists_all_by_default_and_honors_limit(self):
        conn = self.followups_conn()
        for i in range(60):
            self.assertTrue(board.add_note(conn, f"批量备注{i:02d}", self.t0 + i))
        conn.commit()
        conn.close()
        p = self.run_cli("notes")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("备注 60 条", p.stdout)
        self.assertIn("批量备注00", p.stdout)  # 最早一条也必须在（默认打印全部，不受 list_notes 默认 50 限制）
        self.assertIn("批量备注59", p.stdout)
        p3 = self.run_cli("notes", "list", "--limit", "3")
        self.assertEqual(p3.returncode, 0, p3.stderr)
        self.assertIn("备注 3 条", p3.stdout)
        self.assertIn("批量备注59", p3.stdout)
        self.assertNotIn("批量备注00", p3.stdout)
        # 非法 id 删除：not found + 非零退出码，且不误删任何行
        for bad in ("abc", "999999", ""):
            pbad = self.run_cli("notes", "del", bad)
            self.assertNotEqual(pbad.returncode, 0, pbad.stdout)
            self.assertIn("not found", pbad.stdout)
        conn = self.followups_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 60)
        conn.close()


class TestV13NotesLifecycle(TestEnv):
    def test_digest_apply_then_ttl_progression(self):
        self.update_settings(chat_jitter_minutes=0, reminder_echo=False, mood=False, outing=False, chat_ping=False)
        d0 = self.run_json("digest")
        self.assertEqual(d0["notes"], [])
        self.assertIn("notes_legend", d0)
        res = self.run_json("apply", input_text=json.dumps({
            "notes": ["当天嗓子有点哑", {"text": "以后都提前一天提醒", "kind": "pref"}],
        }, ensure_ascii=False))
        self.assertEqual(res["applied"]["notes"], 2)
        d_now = self.run_json("digest")
        self.assertEqual(len(d_now["notes"]), 2)
        self.assertTrue(any(x.startswith("[长期偏好·12-24 记] 以后都提前一天提醒") for x in d_now["notes"]))
        self.assertTrue(any(x.endswith(" 当天嗓子有点哑") and not x.startswith("[") for x in d_now["notes"]))

        # 20 天后：fact 已过期消失，pref 仍在
        self.set_now(self.t0 + 20 * DAY)
        d1 = self.inproc_digest(now=self.t0 + 20 * DAY)
        self.assertEqual(d1["notes"], ["[长期偏好·12-24 记] 以后都提前一天提醒"])
        # 再推进 15 天（共 35 天）：pref 也过期消失
        self.set_now(self.t0 + 35 * DAY)
        d2 = self.inproc_digest(now=self.t0 + 35 * DAY)
        self.assertEqual(d2["notes"], [])
