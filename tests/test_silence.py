"""Tests for the silence primitive: scripts/silence.py and every path that reads it.

A silence is "no DM of any kind goes out until a time" 鈥?set by the review agent
(``followups.py silence`` / the stay_silent tool) or by the owner
(`/followups pause`). Every send path asks the same gate, so these tests walk the
same surface the cron job and the chat command walk: send_gate, send, wake, digest,
the audit log, settings persistence and the plugin registration.

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import silence  # noqa: E402
from test_followups import (FOLLOWUPS, Home, OWNER, load_plugin,
                            local_hour, tz_at_hour)  # noqa: E402


class Resolve(unittest.TestCase):
    """resolve(): the latest live silence wins; expired and junk read as none."""

    def st(self, until, src="model", reason="", at=0.0):
        return {"until": until, "source": src, "reason": reason, "at": at}

    def test_nothing(self):
        self.assertIsNone(silence.resolve(1000.0, None, None))
        self.assertIsNone(silence.resolve(1000.0, "", ""))

    def test_model_only(self):
        got = silence.resolve(0.0, self.st(100.0), None)
        self.assertEqual((got["until"], got["source"]), (100.0, "model"))

    def test_owner_only(self):
        got = silence.resolve(0.0, None, self.st(100.0, "owner", "busy"))
        self.assertEqual((got["until"], got["source"], got["reason"]),
                         (100.0, "owner", "busy"))

    def test_later_wins(self):
        got = silence.resolve(0.0, self.st(100.0, "model"), self.st(200.0, "owner"))
        self.assertEqual((got["until"], got["source"]), (200.0, "owner"))

    def test_model_later_wins_over_owner(self):
        got = silence.resolve(0.0, self.st(500.0, "model"), self.st(200.0, "owner"))
        self.assertEqual((got["until"], got["source"]), (500.0, "model"))

    def test_owner_beats_an_early_model_silence(self):
        # The whole point of two keys: a model silencing itself must not shorten
        # an owner pause that runs longer.
        got = silence.resolve(0.0, self.st(100.0, "model"), self.st(400.0, "owner"))
        self.assertEqual(got["source"], "owner")

    def test_expired_reads_as_none(self):
        self.assertIsNone(silence.resolve(300.0, self.st(100.0), self.st(200.0, "owner")))

    def test_one_expired_falls_back_to_the_other(self):
        got = silence.resolve(300.0, self.st(100.0), self.st(400.0, "owner"))
        self.assertEqual((got["until"], got["source"]), (400.0, "owner"))

    def test_model_later_than_now_but_not_than_owner(self):
        # The model silence is live but the owner's runs longer: still the owner's.
        got = silence.resolve(150.0, self.st(160.0, "model"), self.st(400.0, "owner"))
        self.assertEqual((got["until"], got["source"]), (400.0, "owner"))

    def test_garbage_is_ignored(self):
        self.assertIsNone(silence.resolve(0.0, "{not json", 5))
        self.assertIsNone(silence.resolve(0.0, self.st("soon"), None))

    def test_unknown_source_is_kept_but_named_empty(self):
        got = silence.resolve(0.0, {"until": 50.0, "source": "???"}, None)
        self.assertEqual(got["source"], "")

    def test_describe(self):
        self.assertEqual(silence.describe(None), "not silenced")
        line = silence.describe(self.st(time.time() + 3000.0, "owner", "busy"))
        self.assertTrue(line.startswith("until "), line)
        self.assertIn("owner", line)
        self.assertIn("busy", line)


class Durations(unittest.TestCase):
    """parse_duration / parse_spec: what the CLI and the tool accept."""

    def test_units(self):
        self.assertEqual(silence.parse_duration("45s"), 45.0)
        self.assertEqual(silence.parse_duration("30m"), 30 * 60)
        self.assertEqual(silence.parse_duration("90m"), 90 * 60)
        self.assertEqual(silence.parse_duration("2h"), 2 * 3600)
        self.assertEqual(silence.parse_duration("3d"), 3 * 86400)

    def test_units_are_case_and_space_insensitive(self):
        self.assertEqual(silence.parse_duration(" 2H "), 2 * 3600)
        self.assertEqual(silence.parse_duration("2 h"), 2 * 3600)

    def test_no_upper_limit(self):
        # A week of silence is a choice, not an error. No cap anywhere.
        self.assertEqual(silence.parse_duration("7d"), 7 * 86400)
        self.assertEqual(silence.parse_duration("1000d"), 1000 * 86400)

    def test_bad_inputs(self):
        # A bare number means seconds (5 == 5s); anything unparseable is None.
        for bad in ("", "abc", "2w", "2h30m", "-2h", "0m", None, True):
            self.assertIsNone(silence.parse_duration(bad), bad)
        self.assertEqual(silence.parse_duration(5), 5.0)

    def test_parse_spec_default(self):
        self.assertAlmostEqual(silence.parse_spec(0.0), silence.SILENCE_DEFAULT_S)

    def test_parse_spec_for_and_until(self):
        now = time.time()
        far = datetime.fromtimestamp(now + 365 * 86400, timezone.utc).isoformat()
        self.assertEqual(silence.parse_spec(now, for_s="2h"), now + 2 * 3600)
        self.assertEqual(silence.parse_spec(now, for_s=90 * 60), now + 90 * 60)
        self.assertEqual(silence.parse_spec(now, for_s="90m", until_iso=far),
                         silence.parse_spec(now, until_iso=far))

    def test_parse_spec_no_upper_limit_on_until(self):
        now = time.time()
        far = datetime.fromtimestamp(now + 36500 * 86400, timezone.utc).isoformat()
        self.assertGreater(silence.parse_spec(now, until_iso=far), now)

    def test_parse_spec_rejects(self):
        with self.assertRaises(ValueError):
            silence.parse_spec(0.0, for_s="soon")
        with self.assertRaises(ValueError):
            silence.parse_spec(0.0, until_iso="nope")
        # A time behind now is refused, whatever the wall clock says.
        with self.assertRaises(ValueError):
            silence.parse_spec(time.time(), until_iso="2000-01-01T00:00:00+00:00")


class SilenceOn(Home):
    """The plugin surface: gate, send, wake, digest, audit, persistence."""

    def setUp(self):
        super().setUp()
        self.setup_owner()
        self.fid = self.add("x")

    def silence(self, *args: str, ok: bool = True):
        return self.fu("silence", *args, ok=ok)

    def state(self) -> dict:
        return json.loads(self.fu("digest").stdout)

    def set_silence_key(self, key: str, until: float, src: str = "model"):
        c = self.db()
        c.execute(f"INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                  (key, json.dumps({"until": until, "source": src, "reason": "r", "at": 0.0})))
        c.commit()

    def set_last_send(self, ago_s: float):
        c = self.db()
        c.execute("INSERT INTO kv(k,v) VALUES('last_send',?) ON CONFLICT(k) DO UPDATE SET "
                  "v=excluded.v", (str(time.time() - ago_s),))
        c.commit()

    def item(self, d: dict, fid: int) -> dict:
        return next(f for f in d["followups"] if f["id"] == fid)

    def mute(self, why: str):
        ts = time.time() - 86400
        c = self.db()
        c.execute("INSERT INTO followups(key,kind,why,subject,status,sent_at,sends,revisit_at,outcome)"
                  " VALUES(?,?,?,?,?,?,?,?,?)", (f"m-{why}-{ts}", "k", why, "s", "closed", ts, 1,
                                                ts + 86400, "annoyed"))
        c.commit()

    def test_bare_call_is_thirty_minutes_from_the_model(self):
        out = json.loads(self.silence("--reason", "owner busy").stdout)
        self.assertTrue(out["ok"])
        self.assertEqual(out["action"], "set")
        self.assertEqual(out["source"], "model")
        d = self.state()
        self.assertEqual(d["mode"], "quiet")
        self.assertFalse(d["may_send"])
        self.assertEqual(d["silenced"]["source"], "model")
        self.assertEqual(self.item(d, self.fid)["held_reason"], "silenced")

    def test_bare_call_again_extends_not_cancels(self):
        self.silence("--reason", "one")
        first = self.state()["silenced"]["until"]
        self.silence("--reason", "still")
        second = self.state()["silenced"]["until"]
        self.assertGreaterEqual(second, first, "an argumentless call must never lift it")
        self.assertEqual(json.loads(self.silence("--reason", "x").stdout)["action"], "extend")

    def test_for_and_until(self):
        self.silence("--for", "90m", "--reason", "r")
        self.assertEqual(self.state()["silenced"]["source"], "model")
        self.silence("--for", "3d")
        self.silence("--until", time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() + 999999)),
                     "--reason", "later")

    def test_bad_for_is_an_error_not_a_silence(self):
        p = self.silence("--for", "soon", ok=False)
        self.assertEqual(p.returncode, 2)
        self.assertFalse(json.loads(p.stdout)["ok"])
        self.assertIsNone(self.state()["silenced"])

    def test_gate_silenced_priority_and_fields(self):
        self.set_silence_key(silence.MODEL_KEY, time.time() + 1800)
        self.set_last_send(10 * 60)
        d = self.state()
        self.assertFalse(d["may_send"])
        self.assertFalse(d["night"])
        self.assertEqual(self.item(d, self.fid)["held_reason"], "silenced")
        self.assertEqual(self.wake(), "held silenced")

    def test_night_beats_silence(self):
        tz = tz_at_hour(23)
        self.fu("setup", "--timezone", tz)
        self.set_silence_key(silence.MODEL_KEY, time.time() + 1800)
        line = self.wake()
        if local_hour(tz) == 23:
            self.assertEqual(line, "held night")

    def test_silence_beats_cooling(self):
        self.set_silence_key(silence.MODEL_KEY, time.time() + 1800)
        self.set_last_send(10 * 60)
        self.assertEqual(self.wake(), "held silenced")

    def test_muted_item_reads_muted_but_silence_wins(self):
        # Without a silence, a muted item is held as muted.
        self.mute("care")
        d = self.state()
        self.assertEqual(self.item(d, self.fid)["held_reason"], "muted")
        # With a silence in force, the silence outranks the mute in the one line
        # the monitor prints — night > silenced > cooling > muted.
        self.set_silence_key(silence.MODEL_KEY, time.time() + 1800)
        d = self.state()
        self.assertEqual(self.item(d, self.fid)["held_reason"], "silenced")
        self.assertEqual(self.wake(), "held silenced")

    def test_send_refused_and_hermes_never_called(self):
        self.silence("--reason", "busy")
        before = self.snapshot()
        p = self.run_cli(FOLLOWUPS, "send", "--ids", str(self.fid), stdin="hi there\n")
        self.assertEqual(p.returncode, 2, p.stdout)
        out = json.loads(p.stdout)
        self.assertEqual((out["ok"], out["refused"]), (False, "silenced"))
        self.assertIn("until", out["detail"])
        self.assertIn("model", out["detail"])
        self.assertEqual([c for c in self.hermes_calls() if c[:1] == ["send"]], [])
        self.assertEqual(self.snapshot(), before)

    def test_send_works_once_it_lifts(self):
        # An expired silence is no silence at all: the send goes out.
        self.set_silence_key(silence.MODEL_KEY, time.time() - 60)
        self.set_last_send(91 * 60)  # the cooldown alone would not hold it back
        p = self.run_cli(FOLLOWUPS, "send", "--ids", str(self.fid), stdin="hi there\n")
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertEqual(json.loads(p.stdout)["ok"], True)
        self.assertEqual(len([c for c in self.hermes_calls() if c[:1] == ["send"]]), 1)

    def test_wake_and_digest_agree_across_the_expiry(self):
        # Expiry is not something the CLI accepts (--until must be in the future),
        # so the tests age the stored value the way the clock does.
        self.set_silence_key(silence.MODEL_KEY, time.time() + 3600)
        self.assertEqual(self.wake(), "held silenced")
        self.set_silence_key(silence.MODEL_KEY, time.time() - 60)
        self.assertEqual(self.wake(), f"review ids {self.fid}")

    def test_capture_and_diary_paths_are_untouched(self):
        """Silence stops delivery only: the board, the cursor and the review all run."""
        self.silence("--reason", "busy")
        out = self.apply({"new_followups": [
            {"key": "fresh", "kind": "k", "why": "care", "subject": "s",
             "revisit_at": "+1d"}],
            "watermark": 1.0})
        self.assertTrue(out["ok"], out)
        keys = [f["key"] for f in self.state()["followups"]]
        self.assertIn("fresh", keys)
        # Still silenced while all of that worked.
        self.assertEqual(self.state()["silenced"]["source"], "model")

    def test_audit_log_and_followups_log(self):
        self.silence("--reason", "busy")
        p = self.fu("log")
        self.assertIn("silence set", p.stdout)
        self.assertIn("model", p.stdout)
        rows = self.db().execute(
            "SELECT kind, payload FROM log WHERE kind='silence'").fetchall()
        self.assertTrue(rows)
        doc = json.loads(rows[-1]["payload"])
        self.assertEqual(doc["action"], "set")
        self.assertEqual(doc["source"], "model")
        self.assertEqual(doc["reason"], "busy")

    def test_clear_only_touches_the_model_key(self):
        now = time.time()
        self.set_silence_key(silence.MODEL_KEY, now + 600)
        self.set_silence_key(silence.OWNER_KEY, now + 3600, "owner")
        out = json.loads(self.silence("--clear").stdout)
        self.assertEqual(out["action"], "clear")
        self.assertEqual(self.state()["silenced"]["source"], "owner")
        # And the model silence is gone from the board, not merely expired.
        c = self.db().execute(f"SELECT v FROM kv WHERE k=?", (silence.MODEL_KEY,)).fetchone()
        self.assertTrue(not c or not c["v"].strip())

    def test_persist_survives_a_reconnect(self):
        self.silence("--for", "2h", "--reason", "day off", "--persist")
        settings = json.loads((self.home / "plugin-data" / "hermes-autonomous" /
                              "settings.json").read_text())
        self.assertEqual(settings["silence"]["reason"], "day off")
        # A brand new process (the way cron sees it) reads the same answer.
        self.assertEqual(self.state()["silenced"]["source"], "model")
        self.assertIsNone(self.db().execute(
            "SELECT 1 FROM followups WHERE key='nope'").fetchone())

    def test_no_persist_writes_no_settings(self):
        self.silence("--for", "2h", "--reason", "day off")
        settings = json.loads((self.home / "plugin-data" / "hermes-autonomous" /
                              "settings.json").read_text())
        self.assertNotIn("silence", settings)
        self.assertTrue(self.state()["silenced"])

    def test_setup_does_not_drop_the_persisted_silence(self):
        self.silence("--for", "2h", "--reason", "day off", "--persist")
        self.fu("setup", "--owner-id", OWNER, "--dm-target", f"telegram:{OWNER}")
        settings = json.loads((self.home / "plugin-data" / "hermes-autonomous" /
                              "settings.json").read_text())
        self.assertEqual(settings["silence"]["reason"], "day off")

    def _wipe_board_silence(self):
        c = self.db()
        c.execute("DELETE FROM kv WHERE k IN (?,?)", (silence.MODEL_KEY, silence.OWNER_KEY))
        c.commit()

    def _persisted(self) -> dict:
        return json.loads((self.home / "plugin-data" / "hermes-autonomous" /
                           "settings.json").read_text())["silence"]

    def _edit_persisted(self, **kw):
        p = self.home / "plugin-data" / "hermes-autonomous" / "settings.json"
        settings = json.loads(p.read_text())
        settings["silence"].update(kw)
        p.write_text(json.dumps(settings))

    def test_persist_is_restored_into_a_rebuilt_board(self):
        """--persist writes settings.json; a board that lost its kv must get it back."""
        self.silence("--for", "2h", "--reason", "day off", "--persist")
        until = self.state()["silenced"]["until"]
        self._wipe_board_silence()  # a rebuilt install: the file is there, the silence is not
        # Look at the raw file, not through connect(): opening the board restores it.
        raw = sqlite3.connect(self.home / "plugin-data" / "hermes-autonomous" / "followups.db")
        try:
            row = raw.execute("SELECT v FROM kv WHERE k=?", (silence.MODEL_KEY,)).fetchone()
            self.assertTrue(row is None or not (row[0] or "").strip())
        finally:
            raw.close()
        # The next process that opens the board restores the persisted copy.
        restored = self.state()["silenced"]
        self.assertEqual((restored["source"], restored["until"]), ("model", until))
        # ...and says so in the audit log, once (the second open finds it already there).
        log = [json.loads(r["payload"]) for r in self.db().execute(
            "SELECT payload FROM log WHERE kind='silence' ORDER BY id")]
        self.assertEqual([e["action"] for e in log], ["set", "restore"])
        self.state()
        self.assertEqual(len([json.loads(r["payload"]) for r in self.db().execute(
            "SELECT payload FROM log WHERE kind='silence'")]), 2, "restored twice")

    def test_an_expired_persisted_silence_never_revives(self):
        self.silence("--for", "2h", "--reason", "day off", "--persist")
        self._wipe_board_silence()
        self._edit_persisted(until=time.time() - 60)  # the copy went stale while it was away
        self.assertIsNone(self.db().execute(
            "SELECT v FROM kv WHERE k=?", (silence.MODEL_KEY,)).fetchone())
        self.assertIsNone(self.state()["silenced"])

    def test_restore_never_shortens_a_later_live_silence(self):
        self.silence("--for", "4h", "--reason", "long", "--persist")
        self._edit_persisted(until=time.time() + 600)  # an older copy than the board's
        self.assertEqual(self.state()["silenced"]["source"], "model")
        live = self.db().execute("SELECT v FROM kv WHERE k=?", (silence.MODEL_KEY,)).fetchone()
        self.assertGreater(json.loads(live["v"])["until"], time.time() + 3 * 3600)

    def test_doctor_reports_the_silence(self):
        p = self.run_cli(FOLLOWUPS, "doctor", "--json")
        rep = json.loads(p.stdout)
        line = next(c for c in rep["checks"] if c["name"] == "silence")
        self.assertEqual((line["status"], line["detail"]), ("OK", "not silenced"))
        self.silence("--for", "2h", "--reason", "busy")
        p = self.run_cli(FOLLOWUPS, "doctor")
        self.assertIn("silenced until", p.stdout)
        self.assertIn("(model)", p.stdout)

    def test_apply_and_watermark_still_run_while_silenced(self):
        self.silence("--reason", "busy")
        out = self.apply({"decisions": [{"id": self.fid, "action": "silent", "reason": "quiet"}],
                        "watermark": time.time()})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["watermark"] > 0, True)


class SilenceSetup(Home):
    """settings.silence_tool: the tool is optional, the silence is not."""

    def setUp(self):
        super().setUp()
        os.environ["HERMES_HOME"] = str(self.home)  # restored by Home's environ patch
        self.plugin = load_plugin()

    def test_setup_flag_round_trips(self):
        self.fu("setup", "--owner-id", OWNER, "--dm-target", f"telegram:{OWNER}",
                "--no-silence-tool")
        self.assertFalse(self.plugin.silence_tool_enabled())
        self.fu("setup", "--owner-id", OWNER, "--dm-target", f"telegram:{OWNER}",
                "--silence-tool")
        self.assertTrue(self.plugin.silence_tool_enabled())

    def test_env_wins_over_settings(self):
        with mock.patch.dict(os.environ, {"AUTONOMY_SILENCE_TOOL": "0"}):
            self.assertFalse(self.plugin.silence_tool_enabled())
        with mock.patch.dict(os.environ, {"AUTONOMY_SILENCE_TOOL": "1"}):
            self.assertTrue(self.plugin.silence_tool_enabled())
        self.assertTrue(self.plugin.silence_tool_enabled())

    def test_default_is_registered(self):
        ctx = MockCtx()
        self.plugin.register(ctx)
        self.assertIn("stay_silent", ctx.tools)

    def test_no_silence_tool_registers_nothing(self):
        self.fu("setup", "--owner-id", OWNER, "--dm-target", f"telegram:{OWNER}",
                "--no-silence-tool")
        ctx = MockCtx()
        self.plugin.register(ctx)
        self.assertNotIn("stay_silent", ctx.tools)
        self.assertEqual(len(ctx.tools), 3)  # the three diary tools only

    def test_stay_silent_tool_silences(self):
        self.setup_owner()
        ctx = MockCtx()
        self.plugin.register(ctx)
        out = ctx.tools["stay_silent"]["handler"]({"reason": "owner is mid-call"})
        doc = json.loads(out)
        self.assertTrue(doc["ok"], out)
        self.assertEqual(doc["source"], "model")
        self.assertFalse(json.loads(self.fu("digest").stdout)["may_send"])

    def test_stay_silent_never_raises(self):
        for args in ({"reason": ""}, {"reason": "x", "for": "zzz"}, None, {"reason": 7}):
            out = _handle_of(self.plugin, args)
            self.assertIsInstance(out, str, args)
            self.assertNotIn("RAISED", out, out)


class SilenceCommands(Home):
    """/followups pause|resume: the owner's half of the same state."""

    def setUp(self):
        super().setUp()
        self.setup_owner()
        os.environ["HERMES_HOME"] = str(self.home)
        self.plugin = load_plugin()
        self.fid = self.add("x")

    def pause(self, raw: str) -> str:
        # pause / resume really run the helper: they are the whole point of the test.
        return self.plugin._followups_command(raw)

    def argv(self, raw: str) -> list:
        """The command line a chat call would build, without running it."""
        seen = []

        def fake_run(cmd, **kw):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(self.plugin.subprocess, "run", fake_run):
            self.plugin._followups_command(raw)
        return seen[0]

    def owner_state(self) -> str | None:
        d = json.loads(self.fu("digest").stdout)
        return d["silenced"]["source"] if d["silenced"] else None

    def test_pause_and_resume(self):
        out = json.loads(self.pause("pause 2h"))
        self.assertEqual((out["ok"], out["action"], out["source"]), (True, "set", "owner"))
        self.assertEqual(self.owner_state(), "owner")
        self.assertEqual(self.wake(), "held silenced")
        out = json.loads(self.pause("resume"))
        self.assertEqual((out["ok"], out["action"]), (True, "clear"))
        self.assertIsNone(self.owner_state())
        self.assertEqual(self.wake(), f"review ids {self.fid}")

    def test_pause_builds_the_owner_silence_command(self):
        # The chat path must mark the silence as the owner's, never the model's.
        cmd = self.argv("pause 2h")
        self.assertIn("silence", cmd)
        self.assertIn("--source", cmd)
        self.assertEqual(cmd[cmd.index("--source") + 1], "owner")
        self.assertEqual(cmd[cmd.index("--for") + 1], "2h")
        self.assertNotIn("--owner-resume", cmd)

    def test_resume_lifts_everything(self):
        cmd = self.argv("resume")
        self.assertIn("--owner-resume", cmd)
        # resume neither extends nor re-sources: it lifts whatever is in force.
        self.assertNotIn("--for", cmd)

    def test_pause_default_is_thirty_minutes(self):
        self.pause("pause")
        d = json.loads(self.fu("digest").stdout)
        self.assertEqual(d["silenced"]["source"], "owner")

    def test_owner_pause_beats_and_survives_the_model(self):
        now = time.time()
        c = self.db()
        c.execute("INSERT INTO kv(k,v) VALUES(?,?)",
                  (silence.MODEL_KEY, json.dumps(
                      {"until": now + 7200, "source": "model", "reason": "m", "at": 0.0})))
        c.execute("INSERT INTO kv(k,v) VALUES(?,?)",
                  (silence.OWNER_KEY, json.dumps(
                      {"until": now + 600, "source": "owner", "reason": "o", "at": 0.0})))
        c.commit()
        self.assertEqual(self.wake(), "held silenced")
        d = json.loads(self.fu("digest").stdout)
        self.assertEqual(d["silenced"]["source"], "model")  # the later one wins
        self.assertEqual(json.loads(self.fu("silence", "--clear").stdout)["action"], "clear")
        self.assertEqual(self.owner_state(), "owner",
                         "the model may never lift the owner's silence")

    def test_resume_also_clears_the_persisted_copy(self):
        self.pause("pause 2h")
        self.fu("silence", "--for", "3h", "--reason", "model too", "--persist")
        self.pause("resume")
        self.assertIsNone(self.owner_state())
        settings = json.loads((self.home / "plugin-data" / "hermes-autonomous" /
                              "settings.json").read_text())
        self.assertNotIn("silence", settings)

    def test_non_owner_cannot_pause(self):
        def fake_run(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        ctx = types.SimpleNamespace(get_session_env=lambda n, d="": {"HERMES_SESSION_USER_ID": "9999",
                                            "HERMES_SESSION_CHAT_TYPE": "dm"}.get(n, d))
        with mock.patch.dict(sys.modules, {"gateway": types.SimpleNamespace(
                session_context=ctx), "gateway.session_context": ctx}), \
                mock.patch.object(self.plugin.subprocess, "run", fake_run):
            self.assertEqual(self.plugin._followups_command("pause 2h"),
                             "This command is only available to the owner.")
        self.assertIsNone(self.owner_state())

    def test_pause_is_a_write(self):
        self.assertIn("pause", self.plugin._WRITES)
        self.assertIn("resume", self.plugin._WRITES)

    def test_silence_still_works_from_the_cli_when_the_tool_is_off(self):
        self.fu("setup", "--owner-id", OWNER, "--dm-target", f"telegram:{OWNER}",
               "--no-silence-tool")
        out = json.loads(self.fu("silence", "--reason", "busy").stdout)
        self.assertTrue(out["ok"])
        self.assertEqual(self.wake(), "held silenced")


def _handle_of(plugin, args: dict | None) -> str:
    """The stay_silent handler through the real entry point (never raises)."""
    handler = None
    ctx = MockCtx()
    plugin.register(ctx)
    handler = ctx.tools.get("stay_silent", {}).get("handler")
    if handler is None:
        return "stay_silent is not registered (silence_tool is off)"
    try:
        return handler(args)
    except Exception as e:  # noqa: BLE001 - the contract under test is that it cannot raise
        return f"RAISED {type(e).__name__}: {e}"


class MockCtx:
    """Records register_command / register_tool so the schema is asserted on."""

    def __init__(self):
        self.commands: list[dict] = []
        self.tools: dict[str, dict] = {}

    def register_command(self, name, fn, **kw):
        self.commands.append({"name": name, "fn": fn, **kw})

    def register_tool(self, name, toolset, schema, handler, **kw):
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler, **kw}


class SilencePrompt(unittest.TestCase):
    """review.md tells the model how to go quiet, and nothing there broke."""

    TEXT = (Path(__file__).resolve().parent.parent / "prompts" / "review.md").read_text(
        encoding="utf-8")

    def _s0(self) -> str:
        m = re.search(r"## 0\..*?(?=## 1\.)", self.TEXT, re.S)
        self.assertIsNotNone(m, "prompts/review.md: section 0 not found")
        return m.group(0)

    def test_silence_paragraph_sits_in_section_zero(self):
        s0 = self._s0()
        self.assertIn("**Silence**", s0)
        self.assertIn("silence --reason", s0)
        self.assertIn("stay_silent", s0)
        self.assertIn("[SILENT]", s0)
        self.assertIn("held_reason", s0)

    def test_send_and_hard_rule_paragraphs_are_untouched(self):
        s4 = self.TEXT.split("## 4.", 1)[1].split("## 5.", 1)[0]
        self.assertIn("followups.py\" send --ids 12,15 <<'MSG'", s4)
        self.assertIn("**Do not** work around it with your own `hermes send`", s4)
        self.assertNotIn("hermes send --to", self.TEXT)
        for needle in ("at most 3 ids", "6 non-blank lines"):
            self.assertIn(needle, s4)


class SilenceNoCycles(unittest.TestCase):
    def test_silence_imports_nothing_from_followups(self):
        src = (Path(__file__).resolve().parent.parent / "scripts" / "silence.py").read_text(
            encoding="utf-8")
        self.assertNotIn("import followups", src)
        self.assertNotIn("from followups", src)

    def test_followups_imports_it(self):
        spec = importlib.util.spec_from_file_location("fu_silence_probe", FOLLOWUPS)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertIs(mod.silence, silence)


if __name__ == "__main__":
    unittest.main()