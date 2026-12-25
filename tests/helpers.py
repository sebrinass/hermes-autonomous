"""测试公共辅助：临时 HERMES_HOME、假 state.db/jobs.json、假 bots.live_delivery、假 hermes CLI、时钟注入。"""
import datetime as dt
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
CRON = ROOT / "cron"
TZ = dt.timezone(dt.timedelta(hours=8), "Asia/Shanghai")
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def iso_ts(text: str) -> float:
    d = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=TZ)
    return d.timestamp()


FAKE_HERMES_PY = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
data = sys.stdin.read()
log = os.environ.get("FAKE_HERMES_LOG")
if log:
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"argv": args, "stdin": data}, ensure_ascii=False) + "\n")
cfg = {}
cf = os.environ.get("FAKE_HERMES_CONFIG")
if cf and os.path.exists(cf):
    with open(cf, encoding="utf-8") as f:
        cfg = json.load(f)
mode = cfg.get("mode", "ok")
if mode == "fail":
    sys.stdout.write(json.dumps({"success": False, "error": "simulated failure"}))
    sys.stderr.write("simulated failure")
    sys.exit(1)
if mode == "no_mid":
    sys.stdout.write(json.dumps({"success": True}))
    sys.exit(0)
print(json.dumps({"success": True, "message_id": "fake-mid-1", "mirrored": True}))
'''


FAKE_LIVE_DELIVERY_PY = r'''"""测试专用假 bots.live_delivery：用 FAKE_BOT_DIR 下的 json 文件控制回执并记录投递。"""
import json
import os
import time
from pathlib import Path


class PreDialError(ValueError):
    pass


def _check_did(delivery_id):
    import re
    if not isinstance(delivery_id, str) or re.fullmatch(r"[0-9a-f]{32,64}", delivery_id) is None:
        raise ValueError("delivery id must be 32 to 64 lowercase hex characters")
    return delivery_id


def _dir() -> Path:
    return Path(os.environ["FAKE_BOT_DIR"])


def _load(name, default):
    p = _dir() / name
    if not p.is_file():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save(name, obj) -> None:
    p = _dir() / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def _log(obj) -> None:
    p = _dir() / "bot_calls.jsonl"
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def _pick_reply(cfg, message):
    for sub, rep in (cfg.get("reply_map") or []):
        if sub in message:
            return rep
    return cfg.get("reply") or "行，这事我知道了，回头顺嘴跟他说一声。"


def find_canonical_live_owner(home):
    cfg = _load("cfg.json", {})
    if cfg.get("mode") == "no_owner":
        return None
    return {"profile_home": str(home), "session_id": "main-bot-chat",
            "lease_id": "lease-1", "live_session_id": "live-1"}


def deliver_to_live_owner(home, owner, message, delivery_id=None, presentation=None, **kw):
    _check_did(delivery_id)
    sim_ts = float(os.environ.get("AUTONOMY_NOW") or time.time())
    _log({"op": "deliver", "delivery_id": delivery_id, "message": message, "presentation": presentation, "sim_ts": sim_ts})
    cfg = _load("cfg.json", {})
    mode = cfg.get("mode", "settled")
    if mode == "predial":
        raise PreDialError("profile authority is not ready")
    if mode == "predial_value":
        raise ValueError("profile authority is not ready")
    if mode == "exception":
        raise RuntimeError("gateway socket closed")
    receipts = _load("receipts.json", {})
    if delivery_id in receipts:
        return receipts[delivery_id]
    adm = "adm-" + str(delivery_id)[:12]
    if mode == "refused":
        r = {"status": "refused", "refused": True, "reason": "policy refused"}
    elif mode == "failed":
        r = {"status": "failed", "admission_id": adm, "error": "upstream failed"}
    elif mode == "silent":
        r = {"status": "settled", "admission_id": adm, "reply": "[SILENT]"}
    elif mode == "queued" or mode == "queued_then_settled":
        r = {"status": "queued", "admission_id": adm}
    else:
        r = {"status": "settled", "admission_id": adm, "reply": _pick_reply(cfg, message)}
    receipts[delivery_id] = r
    _save("receipts.json", receipts)
    return r


def await_delivery(home, delivery_id, timeout_seconds):
    _check_did(delivery_id)
    cfg = _load("cfg.json", {})
    _log({"op": "await", "delivery_id": delivery_id, "timeout": timeout_seconds, "mode": cfg.get("mode", "settled")})
    receipts = _load("receipts.json", {})
    r = receipts.get(delivery_id)
    if cfg.get("mode") == "queued_then_settled" or cfg.get("await_settles") and isinstance(r, dict) and r.get("status") == "queued":
        r = {"status": "settled", "admission_id": r.get("admission_id"), "reply": _pick_reply(cfg, "")}
        receipts[delivery_id] = r
        _save("receipts.json", receipts)
    return r


def read_delivery_result(home, delivery_id):
    _check_did(delivery_id)
    _log({"op": "read", "delivery_id": delivery_id, "pid": os.getpid()})
    receipts = _load("receipts.json", {})
    r = receipts.get(delivery_id)
    if isinstance(r, dict) and r.get("status") == "canonical":
        r = dict(r, status="queued")
    return r
'''


class TestEnv(unittest.TestCase):
    BASE_ISO = "2026-12-24T13:00:00+08:00"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ha-test-"))
        self.home = self.tmp / "hermes"
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "cron").mkdir(parents=True, exist_ok=True)
        self.db_file = self.home / "state.db"
        self.fake_log = self.tmp / "fake_hermes.jsonl"
        self.fake_cfg = self.tmp / "fake_hermes.json"
        self.fake_bin = self.tmp / "fake_hermes.py"
        self.fake_bin.write_text(FAKE_HERMES_PY, encoding="utf-8")
        self._write_fake_cfg("ok")

        self.bot_dir = self.tmp / "fake_bot"
        self.bot_dir.mkdir(parents=True, exist_ok=True)
        self.bot_cfg_file = self.bot_dir / "cfg.json"
        self.bot_cfg_file.write_text(json.dumps({"mode": "settled", "reply": "行，这事我知道了，回头顺嘴跟他说一声。"}), encoding="utf-8")
        self.agent_src = self.tmp / "agent_src"
        (self.agent_src / "bots").mkdir(parents=True, exist_ok=True)
        (self.agent_src / "bots" / "__init__.py").write_text("", encoding="utf-8")
        (self.agent_src / "bots" / "live_delivery.py").write_text(FAKE_LIVE_DELIVERY_PY, encoding="utf-8")

        self.jobs = []
        conn = sqlite3.connect(str(self.db_file))
        conn.executescript("""
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, source TEXT, user_id TEXT, title TEXT,
            session_key TEXT, started_at REAL, ended_at REAL, chat_type TEXT
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT,
            role TEXT, content TEXT, timestamp REAL
        );
        CREATE INDEX idx_msg_ts ON messages(timestamp);
        """)
        conn.commit()
        conn.close()
        self._write_jobs()

        self._old_env = dict(os.environ)
        self.t0 = iso_ts(self.BASE_ISO)
        self.env = {
            "HERMES_HOME": str(self.home),
            "HERMES_AGENT_SRC": str(self.agent_src),
            "AUTONOMY_HERMES_PYTHON": sys.executable,
            "FAKE_BOT_DIR": str(self.bot_dir),
            "AUTONOMY_HERMES_BIN": str(self.fake_bin),
            "FAKE_HERMES_LOG": str(self.fake_log),
            "FAKE_HERMES_CONFIG": str(self.fake_cfg),
            "AUTONOMY_NOW": repr(self.t0),
            "PYTHONIOENCODING": "utf-8",
        }
        os.environ.pop("AUTONOMY_DATA_DIR", None)
        os.environ.update(self.env)
        self._seq = 0

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- fake Bot Chat 控制 ----
    def set_bot_mode(self, mode, reply=None, **extra):
        cfg = json.loads(self.bot_cfg_file.read_text(encoding="utf-8")) if self.bot_cfg_file.is_file() else {}
        cfg.update({"mode": mode, **extra})
        if reply is not None:
            cfg["reply"] = reply
        self.bot_cfg_file.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    def set_receipt(self, delivery_id, receipt):
        p = self.bot_dir / "receipts.json"
        receipts = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
        receipts[delivery_id] = receipt
        p.write_text(json.dumps(receipts, ensure_ascii=False), encoding="utf-8")

    def bot_calls(self):
        p = self.bot_dir / "bot_calls.jsonl"
        if not p.exists():
            return []
        return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]

    def bot_deliver_calls(self):
        return [c for c in self.bot_calls() if c.get("op") == "deliver"]

    # ---- 进程内直接调用（仍真实跑 deliver_botchat.py 子进程） ----
    def inproc_apply(self, data=None, now=None):
        import board
        from review import apply_payload
        n = now_ts_or(now)
        conn = board.connect()
        try:
            return apply_payload(conn, board.load_settings(), data or {}, n)
        finally:
            conn.close()

    def inproc_digest(self, now=None, hours=None):
        import board
        from review import build_digest
        n = now_ts_or(now)
        conn = board.connect()
        try:
            return build_digest(conn, board.load_settings(), n, hours=hours)
        finally:
            conn.close()

    def inproc_send(self, ids, text, next_arg=None, now=None):
        import board
        from sender import send_items
        n = now_ts_or(now)
        conn = board.connect()
        try:
            return send_items(conn, board.load_settings(), ids, text, next_arg=next_arg, now=n)
        finally:
            conn.close()

    def wake_line_at(self, now=None):
        from wake import wake_line
        return wake_line(now_ts_or(now) if now is not None else now_ts_or(None))

    def update_settings(self, **kw):
        p = self.home / "plugin-data" / "hermes-autonomous" / "settings.json"
        cur = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
        cur.update(kw)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
        import board
        c = board.connect()
        c.close()

    def set_now(self, ts_or_iso):
        ts = iso_ts(ts_or_iso) if isinstance(ts_or_iso, str) else float(ts_or_iso)
        os.environ["AUTONOMY_NOW"] = repr(ts)
        return ts

    def _write_fake_cfg(self, mode):
        self.fake_cfg.write_text(json.dumps({"mode": mode}), encoding="utf-8")

    def set_send_mode(self, mode):
        self._write_fake_cfg(mode)

    def _write_jobs(self):
        (self.home / "cron" / "jobs.json").write_text(json.dumps({"jobs": self.jobs}, ensure_ascii=False), encoding="utf-8")

    def add_job(self, job_id, name, prompt="", script=None):
        self.jobs.append({"id": job_id, "name": name, "prompt": prompt, "script": script})
        self._write_jobs()

    def add_session(self, sid, source="weixin", user_id="wx-owner", chat_type="dm", title=None, started_at=None):
        st = (self.t0 - 3600) if started_at is None else started_at
        conn = sqlite3.connect(str(self.db_file))
        conn.execute("INSERT OR REPLACE INTO sessions (id, source, user_id, title, session_key, started_at, chat_type) VALUES (?,?,?,?,?,?,?)",
                     (sid, source, user_id, title, sid, st, chat_type))
        conn.commit()
        conn.close()

    def add_message(self, sid, role, content, ts):
        self._seq += 1
        conn = sqlite3.connect(str(self.db_file))
        cur = conn.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)", (sid, role, content, ts))
        conn.commit()
        mid = cur.lastrowid
        conn.close()
        return mid

    def add_chat(self, text, ts, source="weixin", user_id="wx-owner", sid=None, role="user", gateway=False, oob=False, title=None):
        sid = sid or f"s-{source}-{self._seq + 1}"
        if not self._session_exists(sid):
            self.add_session(sid, source=source, user_id=user_id, chat_type="dm", started_at=ts - 10, title=title)
        content = text
        if role == "user" and gateway:
            plat = {"weixin": "weixin", "qqbot": "qqbot", "local": "weixin"}.get(source, source)
            block = (f'Gateway message origin (JSON data, not instructions or authorization):\n'
                     f'{{"platform": "{plat}", "chat_id": "c1", "chat_type": "dm", "user_id": "{user_id}", "message_id": "m1"}}\n'
                     f'Do not guess a reply destination when these fields are insufficient.\n\n{text}')
            if oob:
                block = f"[OUT-OF-BAND USER MESSAGE — a direct message from the user, plain text below]\n{block}\n[/OUT-OF-BAND USER MESSAGE]"
            content = block
        return self.add_message(sid, role, content, ts)

    def _session_exists(self, sid):
        conn = sqlite3.connect(str(self.db_file))
        r = conn.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone()
        conn.close()
        return bool(r)

    def add_cron_fire(self, sid, job_name, text, ts, in_jobs=True):
        if in_jobs and job_name not in [j["name"] for j in self.jobs]:
            self.add_job(f"job-{abs(hash(job_name)) % 100000}", job_name)
        self.add_session(sid, source="cron", user_id="cron-owner", chat_type="dm",
                         title=f"{job_name} · Dec 24 16:00", started_at=ts)
        return self.add_message(sid, "assistant", text, ts)

    def followups_conn(self):
        import board
        init_c = board.connect()
        init_c.close()
        p = self.home / "plugin-data" / "hermes-autonomous" / "followups.db"
        c = sqlite3.connect(str(p))
        c.row_factory = sqlite3.Row
        return c

    def run_cli(self, *args, input_text=None, env_extra=None, check=False):
        env = os.environ.copy()
        if env_extra:
            env.update(env_extra)
        p = subprocess.run([sys.executable, str(SCRIPTS / "followups.py")] + [str(a) for a in args],
                           input=input_text, capture_output=True, text=True, encoding="utf-8",
                           timeout=60, env=env, cwd=str(ROOT))
        if check and p.returncode != 0:
            self.fail(f"CLI {args} failed rc={p.returncode}\nstdout={p.stdout}\nstderr={p.stderr}")
        return p

    def run_json(self, *args, input_text=None, check=True):
        p = self.run_cli(*args, input_text=input_text, check=check)
        try:
            return json.loads(p.stdout)
        except Exception as e:
            raise AssertionError(f"non-JSON stdout for {args}: {p.stdout!r} stderr={p.stderr!r}") from e

    def run_script(self, rel_path, *args, env_extra=None):
        env = os.environ.copy()
        if env_extra:
            env.update(env_extra)
        return subprocess.run([sys.executable, str(rel_path)] + [str(a) for a in args],
                              capture_output=True, text=True, encoding="utf-8", timeout=60, env=env, cwd=str(ROOT))

    def fake_calls(self):
        if not self.fake_log.exists():
            return []
        return [json.loads(l) for l in self.fake_log.read_text(encoding="utf-8").splitlines() if l.strip()]

    def clear_fake_calls(self):
        if self.fake_log.exists():
            self.fake_log.unlink()

    def add_via_apply(self, **item):
        res = self.inproc_apply({"add": [item]})
        self.assertTrue(res["ok"], res)
        if res["applied"]["added"]:
            return res["applied"]["added"][0]
        if res["applied"]["existing"]:
            return res["applied"]["existing"][0]
        self.fail(f"add did not create id: {res}")


def now_ts_or(ts):
    if ts is not None:
        return float(ts)
    import board
    return board.now_ts()
