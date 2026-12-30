"""共享 miniviking 服务、权限策略、URI 契约与实例隔离回归。"""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from aaa.memory import MemoryIdentity, engine_ids, get_engine
from aaa.memory import registry as registry_mod
from aaa.memory.local_ipc import EngineLock, connect
from aaa.memory.migration import shutdown_engine
from aaa.memory.protocol import RecallQuery
from aaa.memory.service_client import ServiceClient
from miniviking.engine import Engine
from miniviking.policy import Policy
from miniviking.service import EngineAlreadyRunning, EngineService
from miniviking.store import ParsedUri, parse_uri


class ServiceCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="mv-service-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "engine"
        self.root.mkdir()
        (self.root / "config.toml").write_text("[embedding]\nenable = false\n", encoding="utf-8")
        self.client = ServiceClient(self.root, auto_start=True)
        self.addCleanup(self.client.close)

    def identity(self, agent: str = "amaterasu", user: str = "alice") -> MemoryIdentity:
        return MemoryIdentity(user_id=user, agent_id=agent)

    def tearDown(self) -> None:
        try:
            if getattr(self.client, "_process", None) is not None:
                self.client.shutdown()
            else:
                shutdown_engine(self.root, timeout=3.0)
        except Exception:
            try:
                shutdown_engine(self.root, timeout=3.0)
            except Exception:
                pass


class ServiceProtocolTest(ServiceCase):
    def test_shared_service_roundtrip_and_user_cognition(self) -> None:
        ident = self.identity()
        self.assertGreaterEqual(len(self.client.tools()), 7)
        self.assertIn("已写入", self.client.call_tool(
            "viking_remember", {"title": "项目约定", "content": "发布前必须跑离线回归。"}, ident,
        ))
        hits = self.client.recall(RecallQuery("离线回归", ident, limit=5))
        self.assertTrue(any("default/alice/agents/amaterasu/memories/" in entry.memory for entry in hits))

        result = self.client.remember_user(ident, title="个人偏好", content="用户偏好简洁设计。")
        self.assertIn("default/alice/memories/", result)
        user_hits = self.client.recall(RecallQuery("简洁设计", ident, limit=5))
        self.assertTrue(any("default/alice/memories/" in entry.memory for entry in user_hits))

    def test_second_instance_on_same_root_is_rejected(self) -> None:
        self.client.status()
        with self.assertRaises(EngineAlreadyRunning):
            EngineService(self.root, idle_timeout=1)

    def test_engine_lock_is_per_root(self) -> None:
        other = self.tmp / "other"
        other.mkdir()
        lock = EngineLock(other)
        self.assertTrue(lock.acquire())
        lock.release()

    def test_client_reconnects_after_service_shutdown(self) -> None:
        self.client.status()
        self.assertTrue(shutdown_engine(self.root, timeout=5.0))
        # 原连接已断开：客户端应重连并按需重新拉起共享引擎。
        self.assertGreaterEqual(len(self.client.tools()), 7)

    def test_policy_corruption_fails_closed(self) -> None:
        (self.root / "policy.toml").write_text("broken = [toml\n", encoding="utf-8")
        self.assertFalse(self.client.access_get("default", "alice", "worker")["read"])
        self.client.shutdown()
        # 损坏的策略文件不会阻止服务启动，但用户认知按拒绝访问处理。

    def test_idle_service_exits_and_releases_lock(self) -> None:
        service = EngineService(self.root, idle_timeout=0.3)
        thread = threading.Thread(target=service.serve_forever, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5.0
            last = None
            while time.monotonic() < deadline:
                try:
                    stream = connect(self.root, timeout=0.2)
                    stream.close()
                    break
                except Exception as exc:
                    last = exc
                    time.sleep(0.05)
            else:
                self.fail(f"服务未在超时内启动：{last}")
            thread.join(timeout=5.0)
            self.assertFalse(thread.is_alive())
            lock = EngineLock(self.root)
            self.assertTrue(lock.acquire())
            lock.release()
        finally:
            if thread.is_alive():
                service.close()
                thread.join(timeout=2.0)

    def test_registry_routes_miniviking_to_shared_client(self) -> None:
        self.assertIn("miniviking", engine_ids())
        with mock.patch.object(registry_mod, "ServiceClient", return_value=self.client) as client_cls, \
                mock.patch.object(registry_mod, "load_engine_root", return_value=self.root):
            engine = get_engine("miniviking", self.tmp / "ignored")
        client_cls.assert_called_once_with(self.root)
        self.assertIs(engine, self.client)

    def test_status_reports_distill_and_old_service_is_unknown(self) -> None:
        from aaa.memory.service_client import parse_distill_status

        info = self.client.status()
        self.assertIn("distill", info)
        self.assertIn(info["distill"]["status"], ("enabled", "mechanical"))
        self.assertEqual(parse_distill_status({"protocol": "v1", "pid": 1}), ("未知", ""))
        self.assertEqual(parse_distill_status({"distill": {"status": "enabled", "reason": ""}}), ("已启用", ""))
        google_tok = "AI" + "zaSyA12345678901234"
        gh_tok = "gh" + "p_abcdefghijklmnopqrstuvwxyz1234"
        slack_tok = "xox" + "b-123456-789012-abcdef"
        label, reason = parse_distill_status({
            "distill": {
                "status": "mechanical",
                "reason": (
                    f"bad Bearer abc123 sk-1234567890 {google_tok} "
                    f"{gh_tok} api_key=mysecretval "
                    "https://user:secretpass@example.com/v1?key=qsecret999 "
                    f"{slack_tok} \x1b]52;c;YWJj\x07\x1b[31mred\x1b[0m\u202eevil"
                ),
            }
        })
        self.assertEqual(label, "机械摘要")
        for leaked in (
            "abc123",
            "sk-1234567890",
            google_tok,
            gh_tok,
            "mysecretval",
            "secretpass",
            "qsecret999",
            slack_tok,
            "\x1b",
            "\u202e",
        ):
            self.assertNotIn(leaked, reason)


class PolicyTest(ServiceCase):
    def test_disable_read_hides_user_cognition_and_contribute_blocks_write(self) -> None:
        ident = self.identity("worker")
        self.assertIn("已写入", self.client.remember_user(
            ident, title="个人偏好", content="用户偏好简洁设计。",
        ))
        self.client.access_set("default", "alice", "worker", read=False, contribute=False)
        hits = self.client.recall(RecallQuery("简洁设计", ident, limit=5))
        self.assertEqual(hits, ())
        blocked = self.client.remember_user(ident, title="新偏好", content="不应写入")
        self.assertIn("无权贡献", blocked)

        # 另一个 Agent 仍按默认策略读取用户认知。
        other = self.identity("reviewer")
        hits = self.client.recall(RecallQuery("简洁设计", other, limit=5))
        self.assertTrue(any("default/alice/memories/" in entry.memory for entry in hits))

    def test_delete_agent_removes_private_content_not_user_cognition(self) -> None:
        ident = self.identity("worker")
        self.client.call_tool(
            "viking_remember", {"title": "私有约定", "content": "worker 私有内容"}, ident,
        )
        self.client.remember_user(ident, title="个人偏好", content="用户偏好简洁设计。")
        private = self.root / "vault/default/alice/agents/worker/memories"
        self.assertTrue(private.exists())
        self.client.delete_agent(ident)
        self.assertFalse(private.exists())
        self.assertTrue((self.root / "vault/default/alice/memories").exists())
        hits = self.client.recall(RecallQuery("简洁设计", self.identity("other"), limit=5))
        self.assertTrue(any("default/alice/memories/" in entry.memory for entry in hits))


class UriContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="mv-uri-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "data"
        self.root.mkdir()
        (self.root / "config.toml").write_text("[embedding]\nenable = false\n", encoding="utf-8")
        self.engine = Engine(self.root)
        self.addCleanup(self.engine.close)

    def test_canonical_uri_and_legacy_alias(self) -> None:
        ident = MemoryIdentity(user_id="alice", agent_id="amaterasu")
        result = self.engine.call_tool(
            "viking_remember", {"title": "兼容测试", "content": "新旧 URI 都可读。"}, ident,
        )
        self.assertIn("viking://default/alice/agents/amaterasu/memories/", result)
        canonical = result.split()[-1]
        legacy = canonical.replace(
            "viking://default/alice/agents/amaterasu/", "viking://alice/aaa-main/",
        )
        read = self.engine.call_tool("viking_read", {"target": legacy, "level": "full"}, ident)
        self.assertIn("新旧 URI 都可读", read)
        self.assertEqual(
            parse_uri("viking://default/alice/memories/x.md"),
            ParsedUri("default", "alice", None, "memories", "x.md"),
        )

    def test_accounts_are_isolated(self) -> None:
        a = MemoryIdentity(user_id="alice", agent_id="amaterasu", account_id="acct-a")
        b = MemoryIdentity(user_id="alice", agent_id="amaterasu", account_id="acct-b")
        self.engine.call_tool("viking_remember", {"title": "账号 A", "content": "只在 A 可见"}, a)
        self.assertEqual(self.engine.call_tool("viking_search", {"query": "可见"}, b), "没有命中。")

    def test_engine_root_and_files_are_private(self) -> None:
        if os.name != "nt":
            self.assertEqual(oct(self.root.stat().st_mode & 0o777), "0o700")
        ident = MemoryIdentity(user_id="alice", agent_id="amaterasu")
        result = self.engine.call_tool(
            "viking_remember", {"title": "权限", "content": "文件应为 0600"}, ident,
        )
        uri = result.split()[-1]
        from miniviking.store import parse_uri

        parsed = parse_uri(uri)
        path = self.root / "vault" / parsed.account / parsed.user / "agents" / parsed.agent / parsed.kind / parsed.rel
        if os.name != "nt":
            self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")

    def test_removed_task_is_not_executed_after_cancel(self) -> None:
        task = {
            "id": "missing-task",
            "kind": "distill",
            "payload": '{"account_id":"default","user":"alice","agent":"amaterasu","journal":"s/r.json"}',
        }
        self.assertEqual(self.engine._run_task(task), "任务已取消")
        self.assertFalse((self.root / "vault/default/alice/agents/amaterasu/memories").exists())


class GovernanceRpcTest(ServiceCase):
    def test_cognition_block_update_export_delete_roundtrip(self) -> None:
        ident = self.identity()
        self.assertIn("已写入", self.client.remember_user(
            ident, title="偏好", content="用户偏好简洁设计。",
        ))
        entries = self.client.cognition_list("default", "alice")
        self.assertEqual(len(entries), 1)
        uri = entries[0]["uri"]
        self.assertIn("已更新", self.client.cognition_update(
            "default", "alice", uri, "用户偏好更简洁的设计。",
        ))
        exported = self.tmp / "cognition.json"
        message = self.client.cognition_export("default", "alice", str(exported))
        self.assertIn("已导出", message)
        self.assertTrue(exported.is_file())
        self.assertIn("更简洁", exported.read_text(encoding="utf-8"))

        self.client.block_add("禁词")
        blocked = self.client.call_tool(
            "viking_remember", {"title": "项目", "content": "包含禁词的内容"}, ident,
        )
        self.assertIn("禁记规则", blocked)
        self.assertEqual(self.client.block_list(), ["禁词"])
        self.client.block_remove("禁词")
        self.assertEqual(self.client.block_list(), [])

        self.assertIn("已删除", self.client.cognition_delete("default", "alice", uri))
        self.assertEqual(self.client.cognition_list("default", "alice"), [])


class PolicyUnitTest(unittest.TestCase):
    def test_corrupt_policy_fails_closed(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="mv-policy-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / "policy.toml").write_text("not = [toml\n", encoding="utf-8")
        policy = Policy(tmp)
        self.assertFalse(policy.can_read("default", "alice", "a"))
        self.assertFalse(policy.can_contribute("default", "alice", "a"))

    def test_policy_defaults_and_roundtrip(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="mv-policy-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        policy = Policy(tmp)
        self.assertTrue(policy.can_read("default", "alice", "a"))
        policy.set_access("default", "alice", "a", read=False, contribute=True)
        self.assertFalse(policy.can_read("default", "alice", "a"))
        self.assertTrue(policy.can_contribute("default", "alice", "a"))
        if os.name != "nt":
            self.assertEqual(oct(policy.path.stat().st_mode & 0o777), "0o600")
        policy.delete_agent("default", "alice", "a")
        self.assertTrue(policy.can_read("default", "alice", "a"))
