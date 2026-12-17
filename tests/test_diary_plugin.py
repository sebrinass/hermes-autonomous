"""Tests for /diary, the three diary tools, and the bundled diary engine."""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_PATH = ROOT / "__init__.py"


def _load_plugin():
    spec = importlib.util.spec_from_file_location(
        "hermes_autonomous_diary_plugin_under_test", PLUGIN_PATH
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load plugin module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeCtx:
    def __init__(self):
        self.tools = []
        self.commands = []

    def register_tool(self, name, toolset, schema, handler, **kwargs):
        self.tools.append(
            {
                "name": name,
                "toolset": toolset,
                "schema": schema,
                "handler": handler,
                "kwargs": kwargs,
            }
        )

    def register_command(self, name, handler, description="", args_hint=""):
        self.commands.append(
            {
                "name": name,
                "handler": handler,
                "description": description,
                "args_hint": args_hint,
            }
        )


class PluginTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "diary-home")
        os.makedirs(self.root)
        self.hermes_home = os.path.join(self._tmp.name, "hermes-home")
        os.makedirs(self.hermes_home)

        self._saved_env = dict(os.environ)

        def restore_env():
            os.environ.clear()
            os.environ.update(self._saved_env)

        self.addCleanup(restore_env)
        for key in list(os.environ):
            if key.startswith(("BUBU_DIARY_", "HERMES_SESSION_", "AUTONOMY_")):
                del os.environ[key]
        os.environ["BUBU_DIARY_HOME"] = self.root
        os.environ["HERMES_HOME"] = self.hermes_home

        # Keep the plugin deterministic inside tests: no real gateway or profile.
        modules = mock.patch.dict(
            sys.modules,
            {
                "gateway": None,
                "gateway.session_context": None,
                "hermes_constants": None,
            },
        )
        modules.start()
        self.addCleanup(modules.stop)

        self.plugin = _load_plugin()
        self.plugin._reset_engine_cache()
        self.ctx = FakeCtx()
        self.plugin.register(self.ctx)
        self.tools = {tool["name"]: tool for tool in self.ctx.tools}
        self.commands = {cmd["name"]: cmd for cmd in self.ctx.commands}

    def set_owner(self, raw: str):
        path = os.path.join(
            self.hermes_home, "plugin-data", "hermes-autonomous", "settings.json"
        )
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump({"owner_id": raw}, fh)

    def write(self, text: str) -> str:
        return self.tools["diary_write"]["handler"]({"text": text})


class RegistrationTests(PluginTestCase):
    def test_register_registers_both_commands_and_the_diary_tools(self):
        self.assertEqual(set(self.commands), {"followups", "diary"})
        diary = {t["name"] for t in self.ctx.tools if t["toolset"] == "bubu_diary"}
        self.assertEqual(diary, {"diary_read", "diary_write", "diary_search"})
        # stay_silent lives in its own toolset; the diary tools never change shape.
        self.assertNotIn("stay_silent", diary)
        for tool in self.ctx.tools:
            if tool["toolset"] == "bubu_diary":
                self.assertIn(tool["name"], diary)
        self.assertEqual(self.commands["diary"]["args_hint"], "[N | search <query>]")

    def test_schemas_have_correct_required_parameters(self):
        read_schema = self.tools["diary_read"]["schema"]
        write_schema = self.tools["diary_write"]["schema"]
        search_schema = self.tools["diary_search"]["schema"]

        self.assertEqual(read_schema["parameters"]["required"], [])
        self.assertEqual(write_schema["parameters"]["required"], ["text"])
        self.assertEqual(search_schema["parameters"]["required"], ["query"])

        read_days = read_schema["parameters"]["properties"]["days"]
        search_limit = search_schema["parameters"]["properties"]["limit"]
        self.assertEqual(read_days["type"], "integer")
        self.assertEqual(read_days["default"], 2)
        self.assertEqual(search_limit["type"], "integer")
        self.assertEqual(search_limit["default"], 20)
        self.assertEqual(
            write_schema["parameters"]["properties"]["text"]["type"], "string"
        )
        self.assertEqual(
            search_schema["parameters"]["properties"]["query"]["type"], "string"
        )


class CommandTests(PluginTestCase):
    def test_empty_args_read_today(self):
        self.write("今天的一条")
        output = self.commands["diary"]["handler"]("")
        self.assertTrue(output.startswith("## "), output)
        self.assertIn("今天的一条", output)

    def test_command_search_hits(self):
        self.write("窗台上的猫")
        command = self.commands["diary"]["handler"]
        self.assertIn("窗台上的猫", command("search 猫"))
        self.assertIn("没有找到", command("search 狗"))

    def test_command_search_keeps_spaces_in_query(self):
        self.write("hello brave world")
        self.assertIn(
            "hello brave world", self.commands["diary"]["handler"]("search brave world")
        )

    def test_command_invalid_args_return_usage_hint(self):
        command = self.commands["diary"]["handler"]
        for raw in ("abc", "search", "search   ", "1 2", "-x"):
            with self.subTest(raw=raw):
                output = command(raw)
                self.assertIsInstance(output, str)
                self.assertIn("用法", output)

    def test_command_clamps_days_and_rejects_non_integer(self):
        class StubEngine:
            def read_recent(self, days=None):
                return "days=%s" % days

        self.plugin._ENGINE = StubEngine()
        self.plugin._ENGINE_PATH = str(self.plugin.DIARY_SCRIPT)
        command = self.commands["diary"]["handler"]

        self.assertEqual(command(""), "days=1")
        self.assertEqual(command("0"), "days=1")
        self.assertEqual(command("3"), "days=3")
        self.assertEqual(command("999"), "days=30")
        self.assertIn("用法", command("abc"))


class ToolTests(PluginTestCase):
    def test_handlers_roundtrip_via_bundled_engine(self):
        read = self.tools["diary_read"]["handler"]
        search = self.tools["diary_search"]["handler"]

        result = json.loads(self.write("插件写入一条"))
        self.assertTrue(result["ok"])
        self.assertIn("插件写入一条", read({"days": 1}))
        self.assertIn("插件写入一条", search({"query": "插件"}))

    def test_search_limit_parameter(self):
        for text in ("猫一", "猫二", "猫三"):
            self.write(text)
        output = self.tools["diary_search"]["handler"]({"query": "猫", "limit": 1})
        self.assertIn("还有 2 条", output)

    def test_daily_limit_gets_human_readable_prefix(self):
        config_path = os.path.join(self.root, "config")
        with open(config_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("MAX_ENTRIES_PER_DAY=1\n")

        first = self.write("第一条")
        self.assertTrue(json.loads(first)["ok"])

        second = self.write("第二条")
        self.assertTrue(second.startswith("今天已经写满 1 条，不再追加。"))
        first_line, payload = second.split("\n", 1)
        self.assertEqual(first_line, "今天已经写满 1 条，不再追加。")
        self.assertEqual(json.loads(payload)["reason"], "daily_limit")

    def test_invalid_tool_arguments_are_error_strings(self):
        read = self.tools["diary_read"]["handler"]
        write = self.tools["diary_write"]["handler"]
        search = self.tools["diary_search"]["handler"]
        self.assertIn("days 必须", read({"days": 0}))
        self.assertIn("limit 必须", search({"query": "x", "limit": 0}))
        self.assertIn("缺少 text 参数", write({"text": "  "}))
        self.assertIn("缺少 query 参数", search({"query": ""}))
        for output in (read(None), write(None), search(None)):
            self.assertIsInstance(output, str)


class OwnerTests(PluginTestCase):
    def setUp(self):
        super().setUp()
        self.set_owner("1000,2000")
        self.write("owner secret entry")

    def run_as(self, raw: str, user=None) -> str:
        command = self.commands["diary"]["handler"]
        if user is None:
            with mock.patch.dict(os.environ):
                os.environ.pop("HERMES_SESSION_USER_ID", None)
                return command(raw)
        with mock.patch.dict(os.environ, {"HERMES_SESSION_USER_ID": user}):
            return command(raw)

    def test_non_owner_is_denied(self):
        for raw in ("", "3", "search secret"):
            with self.subTest(raw=raw):
                self.assertEqual(
                    self.run_as(raw, user="9999"),
                    "This command is only available to the owner.",
                )

    def test_second_identity_is_allowed(self):
        self.assertIn("owner secret entry", self.run_as("", user="2000"))

    def test_owner_is_allowed(self):
        self.assertIn("owner secret entry", self.run_as("", user="1000"))

    def test_no_user_id_is_allowed(self):
        self.assertIn("owner secret entry", self.run_as(""))

    def test_unconfigured_owner_refuses_a_chat_user(self):
        os.unlink(
            os.path.join(
                self.hermes_home,
                "plugin-data",
                "hermes-autonomous",
                "settings.json",
            )
        )
        self.assertEqual(
            self.run_as("", user="1000"),
            "This command is only available to the owner.",
        )

    def test_owner_from_autonomy_env_with_several_ids(self):
        with mock.patch.dict(os.environ, {"AUTONOMY_OWNER_ID": "777,2000"}):
            self.assertIn("owner secret entry", self.run_as("", user="777"))
            self.assertEqual(
                self.run_as("", user="9999"),
                "This command is only available to the owner.",
            )


class ProfileHomeTests(PluginTestCase):
    def test_default_diary_home_follows_profile_home(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("BUBU_DIARY_HOME", None)
            output = self.write("profile entry")
            self.assertTrue(json.loads(output)["ok"])
            self.assertNotIn("BUBU_DIARY_HOME", os.environ)
            read_output = self.commands["diary"]["handler"]("")
            self.assertIn("profile entry", read_output)
            self.assertNotIn("BUBU_DIARY_HOME", os.environ)

        diary_dir = Path(self.hermes_home) / "bubu-diary" / "diary"
        files = list(diary_dir.glob("*.md"))
        self.assertEqual(len(files), 1)
        self.assertIn("profile entry", files[0].read_text(encoding="utf-8"))


class MissingEngineTests(PluginTestCase):
    def missing_engine(self):
        self.plugin.DIARY_SCRIPT = (
            Path(self._tmp.name) / "no-such-dir" / "diary.py"
        )
        self.plugin._reset_engine_cache()

    def test_missing_engine_returns_error_strings(self):
        self.missing_engine()
        read = self.tools["diary_read"]["handler"]
        write = self.tools["diary_write"]["handler"]
        search = self.tools["diary_search"]["handler"]
        command = self.commands["diary"]["handler"]

        outputs = (
            read({"days": 1}),
            write({"text": "不会写入"}),
            search({"query": "不会命中"}),
            command(""),
            command("search x"),
        )
        for output in outputs:
            self.assertIsInstance(output, str)
            self.assertIn("引擎未安装", output)
        self.assertEqual(
            [n for n in os.listdir(self.root) if n == "diary"], []
        )

    def test_broken_engine_returns_readable_error(self):
        broken = Path(self._tmp.name) / "broken_diary.py"
        broken.write_text("def broken(:\n", encoding="utf-8")
        self.plugin.DIARY_SCRIPT = broken
        self.plugin._reset_engine_cache()
        output = self.tools["diary_read"]["handler"]({"days": 1})
        self.assertIsInstance(output, str)
        self.assertIn("读取失败", output)


class DiaryPromptContract(unittest.TestCase):
    def test_review_prompt_has_diary_pass_between_5_and_6(self):
        review = (ROOT / "prompts" / "review.md").read_text(encoding="utf-8")
        self.assertIn("## 5.5 Diary pass (your own notebook)", review)
        self.assertIn("prompts/diary.md", review)
        self.assertLess(review.index("## 5. Write back"), review.index("## 5.5"))
        self.assertLess(
            review.index("## 5.5"), review.index("## 6. Final reply:")
        )
        self.assertIn("## 7. Hard rules", review)

    def test_diary_prompt_uses_bundled_engine_path(self):
        text = (ROOT / "prompts" / "diary.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# Diary (your own notebook)"))
        self.assertIn('"$PLUGIN/scripts/diary.py"', text)
        self.assertNotIn("{{DIARY_BIN}}", text)

    def test_diary_prompt_language_rule(self):
        text = (ROOT / "prompts" / "diary.md").read_text(encoding="utf-8")
        paragraphs = [" ".join(p.split()) for p in text.split("\n\n")]
        matches = [
            p
            for p in paragraphs
            if "owner's own language" in p and "most recent messages" in p
        ]
        self.assertTrue(matches, "language rule missing from prompts/diary.md")

    def test_manifest_and_plugin_expose_diary(self):
        manifest = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
        self.assertIn('version: "0.9.0"', manifest)
        self.assertIn("provides_commands:", manifest)
        self.assertIn("  - diary", manifest)
        self.assertIn("provides_tools:", manifest)
        for tool in ("diary_read", "diary_write", "diary_search"):
            self.assertIn("  - " + tool, manifest)
        init = (ROOT / "__init__.py").read_text(encoding="utf-8")
        self.assertIn("/diary", init)
        self.assertIn("bubu_diary", init)


if __name__ == "__main__":
    unittest.main()
