"""unittest suite for the bundled bubu diary engine (stdlib only)."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

import diary  # noqa: E402

DIARY_SCRIPT = os.path.join(SCRIPTS, "diary.py")


class DiaryTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "home")
        os.makedirs(self.root)
        self.diary_dir = os.path.join(self.root, "diary")

        self._saved_env = dict(os.environ)
        self.addCleanup(self._restore_env)
        for key in list(os.environ):
            if key.startswith("BUBU_DIARY_"):
                del os.environ[key]
        os.environ["BUBU_DIARY_HOME"] = self.root

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self._saved_env)

    def make_config(self, **overrides):
        cli = {}
        for key, value in overrides.items():
            cli[key.upper()] = str(value)
        return diary.load_config(cli)

    def day_path(self, date_str):
        return os.path.join(self.diary_dir, date_str + ".md")

    def read_day(self, date_str):
        with open(self.day_path(date_str), "r", encoding="utf-8") as fh:
            return fh.read()

    def run_cli(self, *args):
        env = dict(os.environ)
        env["BUBU_DIARY_HOME"] = self.root
        for key in list(env):
            if key.startswith("BUBU_DIARY_") and key != "BUBU_DIARY_HOME":
                del env[key]
        return subprocess.run(
            [sys.executable, DIARY_SCRIPT] + list(args),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )


class WriteTests(DiaryTestCase):
    def test_first_write_creates_file_with_title(self):
        cfg = self.make_config()
        result = diary.write_entry(
            "第一次观察", now=datetime(2026, 12, 16, 10, 20), cfg=cfg
        )
        self.assertEqual(
            result,
            {
                "ok": True,
                "date": "2026-12-16",
                "path": self.day_path("2026-12-16"),
                "count": 1,
                "limit": 6,
            },
        )
        self.assertEqual(
            self.read_day("2026-12-16"),
            "# 2026-12-16\n\n- 10:20 第一次观察\n",
        )

    def test_second_write_appends_and_keeps_first(self):
        cfg = self.make_config()
        diary.write_entry("第一条", now=datetime(2026, 12, 16, 9, 0), cfg=cfg)
        before = self.read_day("2026-12-16")
        result = diary.write_entry(
            "第二条", now=datetime(2026, 12, 16, 22, 40), cfg=cfg
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 2)
        content = self.read_day("2026-12-16")
        self.assertTrue(content.startswith(before))
        lines = content.splitlines()
        self.assertEqual(lines[0], "# 2026-12-16")
        self.assertIn("- 09:00 第一条", lines)
        self.assertIn("- 22:40 第二条", lines)
        self.assertEqual(content.count("- 09:00 第一条"), 1)

    def test_daily_limit_rejects_without_touching_file(self):
        cfg = self.make_config(MAX_ENTRIES_PER_DAY=2)
        diary.write_entry("一", now=datetime(2026, 12, 16, 8, 0), cfg=cfg)
        diary.write_entry("二", now=datetime(2026, 12, 16, 9, 0), cfg=cfg)
        before = self.read_day("2026-12-16")
        size_before = os.path.getsize(self.day_path("2026-12-16"))

        result = diary.write_entry("三", now=datetime(2026, 12, 16, 10, 0), cfg=cfg)

        self.assertEqual(
            result,
            {"ok": False, "reason": "daily_limit", "count": 2, "limit": 2},
        )
        self.assertEqual(self.read_day("2026-12-16"), before)
        self.assertEqual(os.path.getsize(self.day_path("2026-12-16")), size_before)
        self.assertNotIn("三", self.read_day("2026-12-16"))

    def test_multiline_input_collapses_to_one_line(self):
        cfg = self.make_config()
        diary.write_entry(
            "第一行\n第二行\r\n\r\n第三行", now=datetime(2026, 12, 16, 8, 5), cfg=cfg
        )
        content = self.read_day("2026-12-16")
        entry_lines = [line for line in content.splitlines() if line.startswith("- ")]
        self.assertEqual(entry_lines, ["- 08:05 第一行 第二行 第三行"])

    def test_empty_input_is_rejected(self):
        cfg = self.make_config()
        result = diary.write_entry("  \n\n ", now=datetime(2026, 12, 16, 8, 5), cfg=cfg)
        self.assertEqual(result, {"ok": False, "reason": "empty"})
        self.assertFalse(os.path.exists(self.day_path("2026-12-16")))

    def test_injected_now_crosses_midnight(self):
        cfg = self.make_config()
        first = diary.write_entry(
            "跨年前", now=datetime(2026, 12, 31, 23, 59), cfg=cfg
        )
        second = diary.write_entry(
            "跨年后", now=datetime(2027, 1, 1, 0, 1), cfg=cfg
        )
        self.assertEqual(first["path"], self.day_path("2026-12-31"))
        self.assertEqual(second["path"], self.day_path("2027-01-01"))
        self.assertIn("- 23:59 跨年前", self.read_day("2026-12-31"))
        self.assertIn("- 00:01 跨年后", self.read_day("2027-01-01"))
        self.assertEqual(
            diary.today_path(now=datetime(2027, 1, 1, 0, 1), cfg=cfg),
            self.day_path("2027-01-01"),
        )


class ReadTests(DiaryTestCase):
    def test_read_returns_days_in_chronological_order(self):
        cfg = self.make_config()
        diary.write_entry("昨天", now=datetime(2026, 12, 15, 23, 0), cfg=cfg)
        diary.write_entry("今天", now=datetime(2026, 12, 16, 8, 0), cfg=cfg)

        output = diary.read_recent(
            days=3, now=datetime(2026, 12, 16, 12, 0), cfg=cfg
        )

        self.assertLess(output.index("## 2026-12-15"), output.index("## 2026-12-16"))
        self.assertIn("- 23:00 昨天", output)
        self.assertIn("- 08:00 今天", output)
        self.assertNotIn("## 2026-12-14", output)
        self.assertNotIn("# 2026-12-15", output.splitlines())

    def test_read_empty_state_is_explicit(self):
        cfg = self.make_config()
        output = diary.read_recent(
            days=2, now=datetime(2026, 12, 16, 12, 0), cfg=cfg
        )
        self.assertIn("没有日记", output)

    def test_read_skips_title_only_file(self):
        cfg = self.make_config()
        os.makedirs(self.diary_dir)
        with open(self.day_path("2026-12-16"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write("# 2026-12-16\n\n")
        output = diary.read_recent(
            days=1, now=datetime(2026, 12, 16, 12, 0), cfg=cfg
        )
        self.assertIn("没有日记", output)


class SearchTests(DiaryTestCase):
    def test_search_returns_matches_newest_first_with_date(self):
        cfg = self.make_config()
        diary.write_entry("猫在窗台", now=datetime(2026, 12, 15, 21, 0), cfg=cfg)
        diary.write_entry("别的内容", now=datetime(2026, 12, 15, 22, 0), cfg=cfg)
        diary.write_entry("猫又睡了", now=datetime(2026, 12, 16, 9, 30), cfg=cfg)

        output = diary.search_entries("猫", cfg=cfg)
        lines = output.splitlines()

        self.assertEqual(lines[0], "2026-12-16  09:30  猫又睡了")
        self.assertEqual(lines[1], "2026-12-15  21:00  猫在窗台")
        self.assertNotIn("别的内容", output)

    def test_search_truncates_and_reports_remaining(self):
        cfg = self.make_config()
        diary.write_entry("猫一", now=datetime(2026, 12, 14, 8, 0), cfg=cfg)
        diary.write_entry("猫二", now=datetime(2026, 12, 15, 8, 0), cfg=cfg)
        diary.write_entry("猫三", now=datetime(2026, 12, 16, 8, 0), cfg=cfg)

        output = diary.search_entries("猫", limit=1, cfg=cfg)

        self.assertIn("2026-12-16", output)
        self.assertNotIn("2026-12-15", output)
        self.assertIn("还有 2 条", output)

    def test_search_without_match_is_explicit(self):
        cfg = self.make_config()
        diary.write_entry("猫在窗台", now=datetime(2026, 12, 16, 9, 0), cfg=cfg)
        output = diary.search_entries("狗", cfg=cfg)
        self.assertIn("没有找到", output)


class ConfigTests(DiaryTestCase):
    def test_default_keys_and_defaults(self):
        self.assertEqual(set(diary.DEFAULTS), set(diary.KEY_ORDER))
        self.assertEqual(
            set(diary.DEFAULTS),
            {"HOME", "DIARY_DIR", "MAX_ENTRIES_PER_DAY", "READ_DAYS", "TIMEZONE"},
        )

        os.environ.pop("BUBU_DIARY_HOME", None)
        os.environ["HOME"] = self._tmp.name
        cfg = diary.load_config()

        expected_home = os.path.join(self._tmp.name, ".hermes", "bubu-diary")
        self.assertEqual(cfg.home, expected_home)
        self.assertEqual(cfg.diary_dir, os.path.join(expected_home, "diary"))
        self.assertEqual(cfg.max_entries_per_day, 6)
        self.assertEqual(cfg.read_days, 2)
        self.assertEqual(cfg.timezone, "")
        self.assertFalse(cfg.config_file_exists)
        self.assertTrue(all(source == "default" for source in cfg.sources.values()))

    def test_file_overrides_default_env_overrides_file_cli_overrides_all(self):
        config_path = os.path.join(self.root, "config")
        with open(config_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(
                "# sample config\n"
                "\n"
                "MAX_ENTRIES_PER_DAY=3\n"
                "READ_DAYS=5\n"
            )

        cfg = diary.load_config()
        self.assertTrue(cfg.config_file_exists)
        self.assertEqual(cfg.max_entries_per_day, 3)
        self.assertEqual(cfg.read_days, 5)
        self.assertEqual(cfg.sources["MAX_ENTRIES_PER_DAY"], "file")
        self.assertEqual(cfg.sources["READ_DAYS"], "file")
        self.assertEqual(cfg.sources["TIMEZONE"], "default")

        os.environ["BUBU_DIARY_MAX_ENTRIES_PER_DAY"] = "4"
        cfg = diary.load_config()
        self.assertEqual(cfg.max_entries_per_day, 4)
        self.assertEqual(cfg.sources["MAX_ENTRIES_PER_DAY"], "env")
        self.assertEqual(cfg.read_days, 5)
        self.assertEqual(cfg.sources["READ_DAYS"], "file")

        cfg = diary.load_config({"READ_DAYS": "7", "MAX_ENTRIES_PER_DAY": "8"})
        self.assertEqual(cfg.read_days, 7)
        self.assertEqual(cfg.max_entries_per_day, 8)
        self.assertEqual(cfg.sources["READ_DAYS"], "cli")
        self.assertEqual(cfg.sources["MAX_ENTRIES_PER_DAY"], "cli")

    def test_config_to_dict_reports_value_and_source(self):
        cfg = self.make_config(READ_DAYS=4)
        data = diary.config_to_dict(cfg)
        self.assertEqual(data["READ_DAYS"], {"value": 4, "source": "cli"})
        self.assertEqual(data["HOME"], {"value": self.root, "source": "env"})
        for removed in ("CRON_JOB_ID", "CRON_JOBS_FILE", "HOOK_MARKER"):
            self.assertNotIn(removed, data)
        self.assertIn("config_file", data)
        self.assertIn("config_file_exists", data)

    def test_invalid_int_config_is_an_error(self):
        with self.assertRaises(diary.ConfigError):
            diary.load_config({"MAX_ENTRIES_PER_DAY": "many"})


class DoctorTests(DiaryTestCase):
    def test_doctor_healthy(self):
        cfg = self.make_config()
        os.makedirs(self.diary_dir)
        diary.write_entry("一条", now=datetime(2026, 12, 16, 9, 0), cfg=cfg)

        report = diary.doctor(now=datetime(2026, 12, 16, 12, 0), cfg=cfg)

        self.assertTrue(report["ok"])
        self.assertEqual(
            set(report["checks"]), {"home", "diary_dir", "timezone", "today"}
        )
        self.assertTrue(report["checks"]["home"]["ok"])
        self.assertTrue(report["checks"]["diary_dir"]["ok"])
        self.assertTrue(report["checks"]["timezone"]["ok"])
        self.assertTrue(report["checks"]["today"]["ok"])
        self.assertIn("1/6", report["checks"]["today"]["detail"])
        self.assertNotIn("hook", report["checks"])

    def test_doctor_missing_diary_dir_is_failure_and_not_created(self):
        cfg = self.make_config()
        report = diary.doctor(now=datetime(2026, 12, 16, 12, 0), cfg=cfg)
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["diary_dir"]["ok"])
        self.assertEqual(report["checks"]["diary_dir"]["status"], "failed")
        self.assertFalse(os.path.exists(self.diary_dir))

    def test_doctor_bad_timezone_reports_fallback(self):
        cfg = self.make_config(TIMEZONE="Not/AZone")
        os.makedirs(self.diary_dir)
        report = diary.doctor(now=datetime(2026, 12, 16, 12, 0), cfg=cfg)
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["timezone"]["ok"])
        self.assertIn("退回本地时间", report["checks"]["timezone"]["detail"])


class CliTests(DiaryTestCase):
    def test_cli_roundtrip(self):
        result = self.run_cli("config")
        self.assertEqual(result.returncode, 0, result.stderr)
        config_data = json.loads(result.stdout)
        self.assertEqual(config_data["HOME"]["source"], "env")
        self.assertEqual(config_data["HOME"]["value"], self.root)

        result = self.run_cli("write", "--text", "CLI 一条")
        self.assertEqual(result.returncode, 0, result.stderr)
        write_data = json.loads(result.stdout)
        self.assertTrue(write_data["ok"])

        result = self.run_cli("read", "--days", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CLI 一条", result.stdout)
        self.assertIn("## ", result.stdout)

        result = self.run_cli("search", "CLI")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CLI 一条", result.stdout)

        result = self.run_cli("today")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), write_data["path"])

        result = self.run_cli("doctor")
        self.assertEqual(result.returncode, 0, result.stderr)
        doctor_data = json.loads(result.stdout)
        self.assertTrue(doctor_data["ok"])
        self.assertNotIn("hook", doctor_data["checks"])

    def test_cli_write_reads_stdin(self):
        result = subprocess.run(
            [sys.executable, DIARY_SCRIPT, "write"],
            input="从标准输入\n第二行\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=dict(os.environ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertTrue(data["ok"])
        with open(data["path"], "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("从标准输入 第二行", content)

    def test_cli_invalid_write_returns_nonzero(self):
        result = self.run_cli("write", "--text", "")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            json.loads(result.stdout), {"ok": False, "reason": "empty"}
        )


if __name__ == "__main__":
    unittest.main()
