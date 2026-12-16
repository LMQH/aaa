"""第二批用户认知治理：敏感拦截、冲突、时间衰减、来源脱敏与 CLI 接线。"""

from __future__ import annotations

import contextlib
import io
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from aaa.cli.commands import memory as memory_mod
from aaa.memory import MemoryIdentity
from miniviking.config import Config, EmbeddingSettings, LLMSettings, RetrievalSettings
from miniviking.engine import Engine


class GovernanceCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="mv-governance-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "engine"
        self.engine = Engine(
            self.root,
            client=None,
            embedder=None,
            config=Config(
                llm=LLMSettings(inherit=False),
                embedding=EmbeddingSettings(enable=False),
            ),
        )
        self.addCleanup(self.engine.close)
        self.ident = MemoryIdentity(
            user_id="alice", agent_id="worker", session_id="s1", run_id="r1",
        )

    def memory_files(self) -> list[Path]:
        return sorted((self.root / "vault/default/alice/agents/worker/memories").glob("*.md"))


class SafetyAndBlockTest(GovernanceCase):
    def test_sensitive_text_is_redacted_before_storage(self) -> None:
        result = self.engine.call_tool(
            "viking_remember",
            {"title": "渠道", "content": "api_key=YOUR_API_KEY_HERE"},
            self.ident,
        )
        self.assertIn("已写入", result)
        text = self.memory_files()[0].read_text(encoding="utf-8")
        self.assertNotIn("YOUR_API_KEY_HERE", text)
        self.assertIn("[REDACTED]", text)

    def test_forget_directive_skips_observation_and_remember(self) -> None:
        self.engine.observe(SimpleNamespace(query="不要记住这个秘密", answer="好的", identity=self.ident))
        journal = self.root / "vault/default/alice/agents/worker/journal"
        self.assertFalse(journal.exists() and any(journal.rglob("*.json")))
        result = self.engine.call_tool(
            "viking_remember", {"title": "秘密", "content": "不要记住这个内容"}, self.ident,
        )
        self.assertIn("禁记规则", result)
        self.assertFalse(self.memory_files())

    def test_blocklist_blocks_tool_and_observation(self) -> None:
        self.engine.block_add("机密项目")
        result = self.engine.call_tool(
            "viking_remember", {"title": "项目", "content": "机密项目方案"}, self.ident,
        )
        self.assertIn("禁记规则", result)
        self.assertEqual(self.engine.block_list(), ["机密项目"])
        self.engine.observe(SimpleNamespace(query="机密项目", answer="x", identity=self.ident))
        journal = self.root / "vault/default/alice/agents/worker/journal"
        self.assertFalse(journal.exists() and any(journal.rglob("*.json")))
        self.engine.block_remove("机密项目")
        self.assertEqual(self.engine.block_list(), [])


class CognitionConflictTest(GovernanceCase):
    def test_explicit_statement_is_not_overwritten_by_inference(self) -> None:
        self.engine.remember_user(
            self.ident, title="偏好", content="用户明确喜欢 A。",
            source_type="user_statement",
        )
        result = self.engine.remember_user(
            self.ident, title="偏好", content="模型推断喜欢 B。",
            source_type="inference",
        )
        self.assertIn("已跳过", result)
        entries = self.engine.list_user_cognition("default", "alice")
        active = [item for item in entries if item["status"] == "active"]
        self.assertEqual(len(active), 1)
        self.assertIn("喜欢 A", active[0]["body"])

    def test_conflicting_inferences_keep_both_until_user_confirms(self) -> None:
        self.engine.remember_user(
            self.ident, title="偏好", content="行为观察 A。", source_type="behavior",
        )
        result = self.engine.remember_user(
            self.ident, title="偏好", content="行为观察 B。", source_type="behavior",
        )
        self.assertIn("已记录冲突", result)
        entries = self.engine.list_user_cognition("default", "alice")
        statuses = {item["status"] for item in entries}
        self.assertIn("active", statuses)
        self.assertIn("conflict", statuses)
        self.assertEqual(len(entries), 2)
        recalled = self.engine.recall(type("Q", (), {
            "text": "观察", "identity": self.ident, "limit": 10,
        })())
        self.assertFalse(any("行为观察 B" in entry.memory for entry in recalled))

        conflict_uri = next(item["uri"] for item in entries if item["status"] == "conflict")
        self.engine.resolve_user_cognition("default", "alice", conflict_uri, "keep")
        after = self.engine.list_user_cognition("default", "alice")
        self.assertNotIn("conflict", {item["status"] for item in after})
        self.assertTrue(any(item["status"] == "active" and "观察 B" in item["body"] for item in after))
        recalled_after = self.engine.recall(type("Q", (), {
            "text": "观察", "identity": self.ident, "limit": 10,
        })())
        self.assertTrue(any("行为观察 B" in entry.memory for entry in recalled_after))

    def test_change_log_and_source_redaction(self) -> None:
        self.engine.remember_user(
            self.ident, title="偏好", content="用户偏好简洁设计。",
        )
        changes = self.root / "vault/default/alice/changes.jsonl"
        self.assertTrue(changes.is_file())
        self.assertIn("worker", changes.read_text(encoding="utf-8"))
        node = self.engine.list_user_cognition("default", "alice")[0]
        self.assertEqual(node["source_agent"], "worker")
        self.engine.delete_agent(self.ident)
        node_after = self.engine.list_user_cognition("default", "alice")[0]
        self.assertIn("用户偏好简洁设计", node_after["body"])
        self.assertEqual(node_after["source_agent"], "")
        self.assertEqual(node_after["source_session"], "")
        self.assertEqual(node_after["source_run"], "")
        self.assertNotIn('"source_agent": "worker"', changes.read_text(encoding="utf-8"))


class TimeDecayTest(unittest.TestCase):
    def test_event_decay_does_not_delete_and_fact_unaffected(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="mv-decay-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        root = tmp / "engine"
        engine = Engine(
            root,
            client=None,
            embedder=None,
            config=Config(
                llm=LLMSettings(inherit=False),
                embedding=EmbeddingSettings(enable=False),
                retrieval=RetrievalSettings(enable=True, event_decay_days=1.0, event_decay_factor=0.5),
            ),
        )
        self.addCleanup(engine.close)
        ident = MemoryIdentity(user_id="alice", agent_id="worker")
        engine.call_tool("viking_remember", {
            "title": "旧事件", "content": "共同关键词 alpha", "memory_type": "event",
        }, ident)
        engine.call_tool("viking_remember", {
            "title": "稳定事实", "content": "共同关键词 alpha", "memory_type": "fact",
        }, ident)
        event_file = next(
            (root / "vault/default/alice/agents/worker/memories").glob("*旧事件*.md"),
        )
        text = event_file.read_text(encoding="utf-8")
        import re

        text = re.sub(r"updated:\s*\d+", "updated: 1000000000", text)
        event_file.write_text(text, encoding="utf-8")
        entries = engine.recall(type("Q", (), {
            "text": "alpha", "identity": ident, "limit": 10,
        })())
        scores = {entry.memory: entry.score for entry in entries}
        event_score = next(score for text, score in scores.items() if "旧事件" in text)
        fact_score = next(score for text, score in scores.items() if "稳定事实" in text)
        self.assertLess(event_score, fact_score)
        self.assertTrue(event_file.is_file())


class CliMemoryGovernanceTest(unittest.TestCase):
    def _state(self, engine):
        ident = MemoryIdentity(user_id="alice", agent_id="worker")
        memory = SimpleNamespace(engine=engine, identity=lambda **_: ident)
        return SimpleNamespace(memory=memory, session_id="s1")

    def test_cognition_access_block_commands_call_engine(self) -> None:
        calls = []

        class FakeEngine:
            def cognition_list(self, account, user):
                calls.append(("list", account, user))
                return [{"status": "active", "title": "偏好", "scope": "global",
                         "source_type": "user_statement", "version": 1,
                         "uri": "viking://default/alice/memories/x.md"}]

            def cognition_delete(self, account, user, uri):
                calls.append(("delete", uri))
                return "已删除"

            def access_get(self, account, user, agent):
                calls.append(("access_get", agent))
                return {"read": True, "contribute": True}

            def access_set(self, account, user, agent, **kwargs):
                calls.append(("access_set", agent, kwargs))
                return {"read": False, "contribute": True}

            def block_list(self):
                return ["秘密"]

            def block_add(self, term):
                calls.append(("block_add", term))
                return ["秘密", term]

            def block_remove(self, term):
                calls.append(("block_remove", term))
                return []

        state = self._state(FakeEngine())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            memory_mod._memory_cognition(state, "list")
            memory_mod._memory_cognition(state, "delete viking://default/alice/memories/x.md")
            memory_mod._memory_access(state, "read off")
            memory_mod._memory_block(state, "list")
            memory_mod._memory_block(state, "add 新禁记")
            memory_mod._memory_block(state, "remove 秘密")
        self.assertIn("偏好", out.getvalue())
        self.assertIn(("delete", "viking://default/alice/memories/x.md"), calls)
        self.assertIn(("access_set", "worker", {"read": False}), calls)
        self.assertIn(("block_add", "新禁记"), calls)
        self.assertIn(("block_remove", "秘密"), calls)

    def test_builtin_reports_unsupported(self) -> None:
        state = SimpleNamespace(memory="builtin", session_id=None)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            memory_mod._memory_cognition(state, "list")
        self.assertIn("不支持", out.getvalue())
