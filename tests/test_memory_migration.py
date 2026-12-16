"""旧 per-Agent miniviking 数据迁移到共享引擎根回归。"""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from aaa.memory.migration import legacy_entries, migrate_all


class MigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="mv-migrate-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / ".aaa"
        self.agent = self.home / "agent" / "agents" / "amaterasu"
        self.agent.mkdir(parents=True)
        self.old_root = self.agent / "memory"
        self.old = self.old_root / "miniviking"
        self.vault = self.old / "vault" / "alice" / "aaa-main"
        self.vault.mkdir(parents=True)
        (self.vault / "memories").mkdir()
        (self.vault / "memories" / "old.md").write_text(
            "---\ntitle: 旧约定\ncreated: 1\nupdated: 2\n---\n发布前必须跑回归。\n",
            encoding="utf-8",
        )
        (self.vault / "journal" / "s1").mkdir(parents=True)
        (self.vault / "journal" / "s1" / "r1.json").write_text('{"query":"q"}', encoding="utf-8")
        (self.old / "models").mkdir()
        (self.old / "models" / "bge.bin").write_bytes(b"weights")
        (self.old / "config.toml").write_text(
            "[embedding]\nenable = false\n", encoding="utf-8",
        )
        # 同数据根其他引擎必须保留
        (self.old_root / "other-engine").mkdir()
        (self.old_root / "other-engine" / "keep.txt").write_text("keep", encoding="utf-8")
        self.engine_root = self.home / "engine"

    def test_migrates_layout_models_config_and_tasks_only_removes_miniviking(self) -> None:
        db = self.old / "state.sqlite3"
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE tasks(id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL,"
            "payload TEXT NOT NULL, message TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,"
            "created INTEGER NOT NULL, updated INTEGER NOT NULL)"
        )
        conn.execute(
            "INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?)",
            ("t1", "embed", "pending",
             '{"user":"alice","agent":"aaa-main","uris":["viking://alice/aaa-main/memories/old.md"]}',
             "", 0, 1, 1),
        )
        conn.commit()
        conn.close()

        self.assertEqual([e.agent_id for e in legacy_entries(self.home)], ["amaterasu"])
        migrated = migrate_all(base_home=self.home, engine_root=self.engine_root)
        self.assertEqual(migrated, ["amaterasu"])

        target = self.engine_root / "vault" / "default" / "alice" / "agents" / "amaterasu"
        self.assertTrue((target / "memories" / "old.md").is_file())
        self.assertTrue((target / "journal" / "s1" / "r1.json").is_file())
        self.assertTrue((self.engine_root / "models" / "bge.bin").is_file())
        self.assertTrue((self.engine_root / "config.toml").is_file())
        self.assertFalse(self.old.exists())
        self.assertTrue((self.old_root / "other-engine" / "keep.txt").is_file())
        conn = sqlite3.connect(str(self.engine_root / "state.sqlite3"))
        payload = conn.execute("SELECT payload FROM tasks WHERE id='t1'").fetchone()[0]
        conn.close()
        self.assertIn('"agent": "amaterasu"', payload)
        self.assertIn("viking://default/alice/agents/amaterasu/memories/old.md", payload)

    def test_migration_rebuilds_existing_index(self) -> None:
        from aaa.memory import MemoryIdentity
        from miniviking.engine import Engine

        self.engine_root.mkdir()
        (self.engine_root / "config.toml").write_text(
            "[embedding]\nenable = false\n", encoding="utf-8",
        )
        existing = Engine(self.engine_root)
        try:
            existing.call_tool(
                "viking_remember",
                {"title": "已有记忆", "content": "迁移前已存在的索引内容"},
                MemoryIdentity("bob", "worker"),
            )
        finally:
            existing.close()
        migrate_all(base_home=self.home, engine_root=self.engine_root)
        reopened = Engine(self.engine_root)
        try:
            hits = reopened.call_tool(
                "viking_search", {"query": "回归"},
                MemoryIdentity("alice", "amaterasu"),
            )
            self.assertIn("旧约定", hits)
            hits2 = reopened.call_tool(
                "viking_search", {"query": "已有记忆"},
                MemoryIdentity("bob", "worker"),
            )
            self.assertIn("已有记忆", hits2)
        finally:
            reopened.close()

    def test_target_conflict_stops_and_keeps_old_data(self) -> None:
        target = self.engine_root / "vault" / "default" / "alice" / "agents" / "amaterasu"
        target.mkdir(parents=True)
        with self.assertRaises(ValueError):
            migrate_all(base_home=self.home, engine_root=self.engine_root)
        self.assertTrue(self.old.is_dir())
        self.assertTrue((self.vault / "memories" / "old.md").is_file())

    def test_shared_old_data_root_between_agents_is_rejected(self) -> None:
        other = self.home / "agent" / "agents" / "worker"
        other.mkdir(parents=True)
        (other / "config.toml").write_text(
            f'[memory]\ndata_root = "{self.old_root}"\n', encoding="utf-8",
        )
        entries = legacy_entries(self.home)
        self.assertEqual(len(entries), 2)
        with self.assertRaises(ValueError):
            migrate_all(base_home=self.home, engine_root=self.engine_root)
        self.assertTrue(self.old.is_dir())
