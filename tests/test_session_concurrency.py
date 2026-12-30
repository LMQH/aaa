import json
import multiprocessing
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from agno.run.agent import RunOutput
from agno.session import AgentSession

from aaa import trust
from aaa.cli import state as state_module
from aaa.cli.commands import session as session_cmd
from aaa.config import instances, loader, settings
from aaa.runtime import agent
from aaa.sessions import index


def _write_sessions(home, sid, ready):
    home = Path(home)
    db_file = home / "data" / "sessions.db"
    with mock.patch.object(agent, "DATA_DIR", db_file.parent), mock.patch.object(agent, "DB_FILE", db_file):
        writer = instances.acquire_session_writer(home, sid)
        assert writer is not None
        try:
            with closing(agent._session_db()) as db:
                ready.wait(timeout=20)
                for turn in range(8):
                    db.upsert_session(AgentSession(session_id=sid, session_data={"session_state": {"turn": turn}}))
                    db.upsert_run(RunOutput(run_id=f"{sid}-{turn}", session_id=sid), sid)
                    index.remember(db_file, f"/work/{sid}", sid)
        finally:
            instances.release_lock(writer)


def _record_trust(filename, root, ready):
    with mock.patch.object(trust, "TRUST_FILE", Path(filename)):
        ready.wait(timeout=20)
        trust.approve({"root": Path(root), "skills": Path(root) / ".aaa" / "skills"}, ["skills"], policy="always")


class SessionConcurrencyTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="aaa-concurrency-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.home = self.root / "agent" / "agents" / "amaterasu"
        self.db_file = self.home / "data" / "sessions.db"
        self.repo = Path(__file__).resolve().parents[1]
        self.env = {
            **os.environ, "AAA_BASE_HOME": str(self.root), "AAA_AGENT": "amaterasu",
            "AGNO_TELEMETRY": "false", "PYTHONPATH": str(self.repo / "src"),
            "PYTHONIOENCODING": "utf-8",
        }

    def _spawn_workers(self, target, arguments):
        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(len(arguments))
        workers = [ctx.Process(target=target, args=(*args, barrier)) for args in arguments]
        for worker in workers:
            worker.start()
        try:
            for worker in workers:
                worker.join(25)
            self.assertEqual([worker.exitcode for worker in workers], [0] * len(arguments))
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()
                    worker.join()
                worker.close()

    def test_different_sessions_write_complete_native_rows_to_same_sqlite(self):
        ids = [f"session-{n}" for n in range(4)]
        self._spawn_workers(_write_sessions, [(str(self.home), sid) for sid in ids])
        with closing(sqlite3.connect(self.db_file)) as conn:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        with mock.patch.object(agent, "DATA_DIR", self.db_file.parent), mock.patch.object(
            agent, "DB_FILE", self.db_file,
        ), closing(agent._session_db()) as db:
            for sid in ids:
                session = db.get_session(sid)
                self.assertEqual(session.session_data["session_state"], {"turn": 7})
                self.assertEqual({run.run_id for run in db.get_runs(session_id=sid)}, {f"{sid}-{i}" for i in range(8)})
                self.assertEqual(index.latest(self.db_file, f"/work/{sid}"), sid)

    def test_process_crash_releases_writer_without_deleting_lock_file(self):
        command = """
import sys, time
from pathlib import Path
from aaa.config.instances import acquire_session_writer
writer = acquire_session_writer(Path(sys.argv[1]), sys.argv[2])
if writer is None:
    raise SystemExit(1)
print("ready", flush=True)
while True:
    time.sleep(10)
"""
        with subprocess.Popen(
            [sys.executable, "-c", command, str(self.home), "existing-full-id"],
            env=self.env, stdout=subprocess.PIPE, text=True,
        ) as process:
            try:
                self.assertEqual(process.stdout.readline().strip(), "ready")
                self.assertIsNone(instances.acquire_session_writer(self.home, "existing-full-id"))
                other = instances.acquire_session_writer(self.home, "existing-full-id-2")
                self.assertIsNotNone(other)
                instances.release_lock(other)
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=10)
        writer = instances.acquire_session_writer(self.home, "existing-full-id")
        self.assertIsNotNone(writer)
        path = Path(writer.name)
        instances.release_lock(writer)
        self.assertTrue(path.is_file())

    def test_switch_and_delete_conflict_keep_old_session_and_writer(self):
        old = instances.acquire_session_writer(self.home, "old")
        busy = instances.acquire_session_writer(self.home, "busy")
        self.addCleanup(instances.release_lock, busy)
        state = mock.Mock(
            spec=state_module.AppState,
            session_id="old", session_writer=old,
            _session_guard=state_module.RLock(), settings=settings.Settings(),
        )
        self.addCleanup(lambda: instances.release_lock(state.session_writer))
        state.runnable = mock.Mock()
        with mock.patch.object(state_module, "HOME_DIR", self.home), mock.patch.object(session_cmd, "HOME_DIR", self.home):
            with self.assertRaises(instances.SessionBusyError):
                state_module.AppState.select_session(state, AgentSession(session_id="busy"))
            with self.assertRaises(instances.SessionBusyError):
                session_cmd._delete_session(state, "busy")
            self.assertEqual(state.session_id, "old")
            self.assertIsNone(instances.acquire_session_writer(self.home, "old"))
            state.runnable.db.delete_session.assert_not_called()
            state._switch_session.assert_not_called()

            state._switch_session.side_effect = RuntimeError("assembly failed")
            with self.assertRaisesRegex(RuntimeError, "assembly failed"):
                state_module.AppState.select_session(state, AgentSession(session_id="free"))
            released = instances.acquire_session_writer(self.home, "free")
            self.assertIsNotNone(released)
            instances.release_lock(released)
            self.assertIsNone(instances.acquire_session_writer(self.home, "old"))

            def switch(sid, **_):
                state.session_id = sid

            state._switch_session.side_effect = switch
            state_module.AppState.select_session(state, AgentSession(session_id="free"))
            released = instances.acquire_session_writer(self.home, "old")
            self.assertIsNotNone(released)
            instances.release_lock(released)
            self.assertIsNone(instances.acquire_session_writer(self.home, "free"))

    def test_noninteractive_resume_and_continue_keep_json_error_contract(self):
        seed = """
import os
from aaa.config.instances import ensure_default_agent
from aaa.config.loader import save_config
from aaa.config.paths import DB_FILE
from aaa.runtime.agent import _session_db
from aaa.sessions.index import remember
from agno.session import AgentSession
ensure_default_agent()
save_config({"default":{"provider":"test","model":"model"},"providers":{"test":{
    "api":"openai-completions","base_url":"http://127.0.0.1:1/v1","api_key":"fixture","models":["model"]}}})
db=_session_db()
db.upsert_session(AgentSession(session_id="abcdef000000", metadata={"cwd":os.getcwd()}))
db.close()
remember(DB_FILE, os.getcwd(), "abcdef000000")
"""
        subprocess.run([sys.executable, "-c", seed], cwd=self.root, env=self.env, check=True, timeout=20)
        writer = instances.acquire_session_writer(self.home, "abcdef000000")
        self.assertIsNotNone(writer)
        self.addCleanup(instances.release_lock, writer)
        for args in (("-r", "abcdef"), ("-c",)):
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, "-m", "aaa", "--mode", "json", *args, "offline"],
                    cwd=self.root, env=self.env, capture_output=True, text=True, timeout=20,
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(len(result.stdout.splitlines()), 1, result.stderr)
                line, = result.stdout.splitlines()
                error = json.loads(line)
                self.assertEqual((error["type"], error["error_type"]), ("error", "SessionBusyError"))

    def test_stale_config_requires_reload_before_reapplying(self):
        secret = self.home / "secret.yaml"
        prefs = self.home / "config.toml"
        config = {"providers": {"test": {
            "base_url": "https://test.invalid", "api_key": "fixture", "models": ["model"],
        }}}
        with mock.patch.object(loader, "SECRET_FILE", secret), mock.patch.object(settings, "CONFIG_FILE", prefs):
            first = settings.load_settings()
            second = settings.load_settings()
            self.assertIsNone(loader.load_config(first))
            self.assertIsNone(loader.load_config(second))
            loader.save_config(config, settings=first)
            with self.assertRaisesRegex(settings.ConfigConflictError, "重新载入"):
                loader.save_config(config, settings=second)
            second = settings.load_settings()
            loader.load_config(second)
            first.set("ui.theme", "light")
            settings.save(first)
            second.set("ui.theme", "contrast")
            with self.assertRaisesRegex(settings.ConfigConflictError, "重新载入"):
                settings.save(second)
            reloaded = settings.load_settings()
            self.assertEqual(reloaded.get("ui.theme"), "light")
            reloaded.set("ui.theme", "contrast")
            settings.save(reloaded)
            self.assertEqual(settings.load_settings().get("ui.theme"), "contrast")

    def test_concurrent_trust_updates_preserve_both_directories(self):
        trust_file = self.home / "data" / "trusted" / "repos.json"
        roots = ["/a", "/b"]
        self._spawn_workers(_record_trust, [(str(trust_file), root) for root in roots])
        expected = {str(Path(root)): {"skills": trust.ALWAYS} for root in roots}
        self.assertEqual(json.loads(trust_file.read_text()), expected)
