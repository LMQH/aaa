"""旧 per-Agent miniviking 数据迁移到共享引擎根回归。"""

from __future__ import annotations

import contextlib
import io
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aaa.memory.migration import MigrationCancelled, legacy_entries, migrate_all


class MigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="mv-migrate-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / ".aaa"
        self.agent = self.home / "agent" / "agents" / "amaterasu"
        self.agent.mkdir(parents=True)
        self.old_root = self.agent / "memory"
        self.old = self.old_root / "miniviking"
        (self.agent / "secret.yaml").write_text(
            "version: 2\n"
            "default:\n  provider: test\n  model: test-chat\n"
            "providers:\n"
            "  test:\n"
            "    name: Test\n"
            "    api: openai\n"
            "    base_url: https://api.example.test/v1\n"
            "    api_key: test-key\n"
            "    models:\n"
            "      - id: test-chat\n        context_window: 128000\n"
            "      - id: test-memory\n        context_window: 128000\n"
            "      - id: test-embed\n        kind: embedding\n        dimensions: 512\n",
            encoding="utf-8",
        )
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
            "[embedding]\nenable = false\n"
            "[llm]\ninherit = false\nprovider = \"test\"\nmodel = \"test-chat\"\n"
            "base_url = \"https://api.example.test/v1\"\napi_key = \"test-key\"\n",
            encoding="utf-8",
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

    def test_inherit_true_materializes_default_memory_role(self) -> None:
        migrate_all(base_home=self.home, engine_root=self.engine_root)
        from miniviking.config import LLMSettings, load
        from miniviking.llm import resolve

        config = load(self.engine_root)
        self.assertFalse(config.llm.inherit)
        self.assertEqual(config.llm.provider, "test")
        self.assertEqual(config.llm.model, "test-chat")
        self.assertEqual(config.llm.base_url, "https://api.example.test/v1")
        self.assertEqual(config.llm.api_key, "test-key")
        resolved = resolve(LLMSettings(**{
            "inherit": config.llm.inherit, "provider": config.llm.provider,
            "model": config.llm.model, "base_url": config.llm.base_url,
            "api_key": config.llm.api_key,
        }))
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.model, "test-chat")

    def test_inherit_true_prefers_agent_memory_role(self) -> None:
        (self.agent / "config.toml").write_text(
            "[model_types]\nmemory = { provider = \"test\", model = \"test-memory\" }\n",
            encoding="utf-8",
        )
        migrate_all(base_home=self.home, engine_root=self.engine_root)
        config = __import__("miniviking.config", fromlist=["load"]).load(self.engine_root)
        self.assertEqual((config.llm.provider, config.llm.model), ("test", "test-memory"))

    def test_host_embedding_materializes_agent_memory_embed_role(self) -> None:
        (self.agent / "config.toml").write_text(
            "[model_types]\n"
            "memory_embed = { provider = \"test\", model = \"test-embed\" }\n",
            encoding="utf-8",
        )
        old_config = self.old / "config.toml"
        old_config.write_text(
            "[llm]\ninherit = false\nprovider = \"x\"\nmodel = \"m\"\n"
            "base_url = \"https://api.example.test/v1\"\napi_key = \"test-key\"\n"
            "[embedding]\nprovider = \"host\"\nenable = true\n",
            encoding="utf-8",
        )
        migrate_all(base_home=self.home, engine_root=self.engine_root)
        config = __import__("miniviking.config", fromlist=["load"]).load(self.engine_root)
        self.assertEqual(config.embedding.provider, "api")
        self.assertEqual(config.embedding.model, "test-embed")
        self.assertEqual(config.embedding.base_url, "https://api.example.test/v1")
        self.assertEqual(config.embedding.api_key, "test-key")
        self.assertEqual(config.embedding.dimensions, 512)

    def test_host_embedding_without_role_reports_and_keeps_old_data(self) -> None:
        (self.old / "config.toml").write_text(
            "[llm]\ninherit = false\nprovider = \"x\"\nmodel = \"m\"\n"
            "base_url = \"https://api.example.test/v1\"\napi_key = \"test-key\"\n"
            "[embedding]\nprovider = \"host\"\n",
            encoding="utf-8",
        )
        with self.assertRaises(ValueError) as ctx:
            migrate_all(base_home=self.home, engine_root=self.engine_root)
        self.assertIn("无法解析", str(ctx.exception))
        self.assertTrue(self.old.is_dir())
        self.assertFalse((self.engine_root / "vault").exists())

    def test_inherit_true_non_openai_protocol_reports_and_keeps_old_data(self) -> None:
        secret = self.agent / "secret.yaml"
        secret.write_text(
            "version: 2\n"
            "default:\n  provider: test\n  model: test-chat\n"
            "providers:\n  test:\n    api: anthropic\n"
            "    base_url: https://api.example.test/v1\n    api_key: test-key\n"
            "    models:\n      - id: test-chat\n        context_window: 128000\n",
            encoding="utf-8",
        )
        with self.assertRaises(ValueError) as ctx:
            migrate_all(base_home=self.home, engine_root=self.engine_root)
        self.assertIn("非 OpenAI 兼容协议", str(ctx.exception))
        self.assertTrue(self.old.is_dir())
        self.assertFalse((self.engine_root / "vault").exists())

    def test_explicit_llm_config_is_preserved_without_secret(self) -> None:
        (self.agent / "secret.yaml").unlink()
        old_text = (
            "[llm]\ninherit = false\nprovider = \"x\"\nmodel = \"m\"\n"
            "base_url = \"https://api.example.test/v1\"\napi_key = \"test-key\"\n"
            "[embedding]\nenable = false\n"
        )
        (self.old / "config.toml").write_text(old_text, encoding="utf-8")
        migrate_all(base_home=self.home, engine_root=self.engine_root)
        self.assertEqual((self.engine_root / "config.toml").read_text(encoding="utf-8"), old_text)

    def test_conflicting_agent_configs_stop_before_copy(self) -> None:
        other = self.home / "agent" / "agents" / "worker"
        other.mkdir(parents=True)
        (other / "secret.yaml").write_text(
            "version: 2\n"
            "default:\n  provider: test\n  model: test-memory\n"
            "providers:\n  test:\n    api: openai\n"
            "    base_url: https://api.example.test/v1\n    api_key: test-key\n"
            "    models:\n      - id: test-chat\n        context_window: 128000\n"
            "      - id: test-memory\n        context_window: 128000\n",
            encoding="utf-8",
        )
        other_old = other / "memory" / "miniviking"
        (other_old / "vault" / "alice" / "aaa-main" / "memories").mkdir(parents=True)
        (other_old / "config.toml").write_text("[embedding]\nenable = false\n", encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            migrate_all(base_home=self.home, engine_root=self.engine_root)
        self.assertIn("不一致", str(ctx.exception))
        self.assertTrue(self.old.is_dir())
        self.assertTrue(other_old.is_dir())
        self.assertFalse((self.engine_root / "vault").exists())

    def _add_other_agent_with_different_model(self) -> Path:
        other = self.home / "agent" / "agents" / "worker"
        other.mkdir(parents=True)
        (other / "secret.yaml").write_text(
            "version: 2\n"
            "default:\n  provider: test\n  model: test-memory\n"
            "providers:\n  test:\n    api: openai\n"
            "    base_url: https://api.example.test/v1\n    api_key: test-key\n"
            "    models:\n      - id: test-chat\n        context_window: 128000\n"
            "      - id: test-memory\n        context_window: 128000\n",
            encoding="utf-8",
        )
        other_old = other / "memory" / "miniviking"
        (other_old / "vault" / "alice" / "aaa-main" / "memories").mkdir(parents=True)
        (other_old / "config.toml").write_text("[embedding]\nenable = false\n", encoding="utf-8")
        return other_old

    def test_conflict_resolver_can_unify_configs(self) -> None:
        other_old = self._add_other_agent_with_different_model()
        chosen = {}

        def resolve(configs):
            chosen.update(configs)
            return configs["amaterasu"]

        migrated = migrate_all(
            base_home=self.home, engine_root=self.engine_root, resolve_conflict=resolve,
        )
        self.assertEqual(sorted(migrated), ["amaterasu", "worker"])
        self.assertEqual(chosen["amaterasu"]["llm"]["model"], "test-chat")
        self.assertEqual(chosen["worker"]["llm"]["model"], "test-memory")
        config = __import__("miniviking.config", fromlist=["load"]).load(self.engine_root)
        self.assertEqual(config.llm.model, "test-chat")
        self.assertFalse(self.old.exists())
        self.assertFalse(other_old.exists())

    def test_conflict_resolver_cancel_keeps_old_data(self) -> None:
        other_old = self._add_other_agent_with_different_model()
        with self.assertRaises(MigrationCancelled):
            migrate_all(
                base_home=self.home, engine_root=self.engine_root,
                resolve_conflict=lambda _configs: None,
            )
        self.assertTrue(self.old.is_dir())
        self.assertTrue(other_old.is_dir())
        self.assertFalse((self.engine_root / "vault").exists())

    def test_cli_unify_config_prompts_each_difference_and_masks_secrets(self) -> None:
        from aaa.cli import app as app_mod

        configs = {
            "amaterasu": {"llm": {"model": "a", "api_key": "key-a"}},
            "worker": {"llm": {"model": "b", "api_key": "key-b"}},
        }
        seen_titles = []
        seen_labels = []

        def choose(title, items, **_kwargs):
            seen_titles.append(title)
            seen_labels.extend(item.label for item in items)
            return items[0].value

        buf = io.StringIO()
        with mock.patch.object(app_mod.picker, "choose", side_effect=choose), \
                contextlib.redirect_stdout(buf):
            unified = app_mod._unify_miniviking_config(configs)
        self.assertEqual(set(seen_titles), {"llm.api_key 统一为", "llm.model 统一为"})
        self.assertEqual(unified["llm"], {"model": "a", "api_key": "key-a"})
        self.assertNotIn("key-a", buf.getvalue())
        self.assertNotIn("key-b", buf.getvalue())
        self.assertIn("***", " ".join(seen_labels))

    def test_cli_unify_config_cancel(self) -> None:
        from aaa.cli import app as app_mod

        configs = {"a": {"llm": {"model": "a"}}, "b": {"llm": {"model": "b"}}}
        with mock.patch.object(app_mod.picker, "choose", return_value=app_mod.picker.BACK), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(app_mod._unify_miniviking_config(configs))

    def test_shared_old_data_root_between_agents_is_rejected(self) -> None:
        other = self.home / "agent" / "agents" / "worker"
        other.mkdir(parents=True)
        (other / "config.toml").write_text(
            f'[memory]\ndata_root = "{self.old_root.as_posix()}"\n', encoding="utf-8",
        )
        entries = legacy_entries(self.home)
        self.assertEqual(len(entries), 2)
        with self.assertRaises(ValueError):
            migrate_all(base_home=self.home, engine_root=self.engine_root)
        self.assertTrue(self.old.is_dir())
