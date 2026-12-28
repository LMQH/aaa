"""P1 验收：四层模型治理内核、模型种类强约束与 config.toml 持久化。"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from aaa.config import loader as config_loader
from aaa.config import settings as config_settings
from aaa.model.catalog import ModelRef, NotFound, Resolved, from_config
from aaa.model.governance import (
    CHAT_TABLE_DEEP,
    CHAT_TABLE_DEFAULT,
    CHAT_TABLE_FAST,
    EMBED_TABLE_DEFAULT,
    ROLE_CHAT,
    ROLE_JUDGE,
    ROLE_KNOWLEDGE_EMBED,
    ROLE_MEMORY,
    ROLE_MEMORY_EMBED,
    ROLE_TINY,
    ModelTargetUnavailableError,
    RoleBinding,
    TableEntry,
    audit_target,
    build_channel_attribution,
    default_governance,
    parse_governance,
    resolve_role,
    resolve_table,
)
from aaa.model.provider import MODEL_KIND_EMBEDDING, MODEL_KIND_LLM


def _sample_config() -> dict:
    return {
        "version": 2,
        "default": {"provider": "alpha", "model": "chat-a"},
        "enabled_models": [],
        "providers": {
            "alpha": {
                "name": "Alpha",
                "api": "openai",
                "base_url": "https://alpha.example/v1",
                "api_key": "k-alpha",
                "models": [
                    {"id": "chat-a", "context_window": 200_000, "vision": True},
                    {"id": "shared-id", "context_window": 128_000, "vision": False},
                    {"id": "embed-a", "kind": "embedding", "dimensions": 1024},
                ],
            },
            "beta": {
                "name": "Beta",
                "api": "openai-completions",
                "base_url": "https://beta.example/v1",
                "api_key": "k-beta",
                "models": [
                    {"id": "chat-b", "context_window": 64_000, "vision": False},
                    {"id": "shared-id", "context_window": 128_000, "vision": False},
                    {"id": "embed-b", "kind": "embedding", "dimensions": 1536},
                ],
            },
        },
    }


class ModelKindAndLoaderTest(unittest.TestCase):
    def test_normalize_preserves_embedding_kind_and_dimensions(self) -> None:
        settings = config_settings.Settings()
        raw = {
            "providers": {
                "emb-only": {
                    "api": "openai-completions",
                    "base_url": "https://emb.example/v1",
                    "api_key": "k1",
                    "models": [{"id": "bge-m3", "kind": "embedding", "dimensions": 1024}],
                },
                "main": {
                    "api": "openai",
                    "base_url": "https://main.example/v1",
                    "api_key": "k2",
                    "models": [
                        {"id": "bge-local", "kind": "embedding", "dimensions": 512},
                        {"id": "gpt-main", "context_window": 128_000, "dimensions": 999},
                    ],
                },
            },
        }
        normalized = config_loader.normalize_config(raw, settings)
        assert normalized is not None
        # default 自动优先选择 LLM 模型，而非首个 embedding 模型
        self.assertEqual(normalized["default"], {"provider": "main", "model": "gpt-main"})

        catalog = from_config(normalized, settings)
        self.assertEqual(catalog.kind("emb-only", "bge-m3"), MODEL_KIND_EMBEDDING)
        self.assertEqual(catalog.dimensions("emb-only", "bge-m3"), 1024)
        self.assertEqual(catalog.kind("main", "gpt-main"), MODEL_KIND_LLM)
        self.assertIsNone(catalog.dimensions("main", "gpt-main"))

        self.assertEqual(catalog.refs(kind=MODEL_KIND_LLM), (ModelRef("main", "gpt-main"),))
        self.assertEqual(
            catalog.refs(kind=MODEL_KIND_EMBEDDING),
            (ModelRef("emb-only", "bge-m3"), ModelRef("main", "bge-local")),
        )
        self.assertIsInstance(catalog.resolve("bge-m3", kind=MODEL_KIND_LLM), NotFound)
        resolved = catalog.resolve("bge-m3", kind=MODEL_KIND_EMBEDDING)
        self.assertIsInstance(resolved, Resolved)
        self.assertEqual(resolved.ref, ModelRef("emb-only", "bge-m3"))

    def test_invalid_kind_or_dimensions_raises_config_error(self) -> None:
        settings = config_settings.Settings()
        bad_kind = {
            "providers": {
                "p": {
                    "base_url": "https://p.example/v1",
                    "api_key": "k",
                    "models": [{"id": "m", "kind": "video"}],
                }
            }
        }
        with self.assertRaises(config_loader.ConfigError):
            config_loader.normalize_config(bad_kind, settings)

        bad_dim = {
            "providers": {
                "p": {
                    "base_url": "https://p.example/v1",
                    "api_key": "k",
                    "models": [{"id": "m", "kind": "embedding", "dimensions": -1}],
                }
            }
        }
        with self.assertRaises(config_loader.ConfigError):
            config_loader.normalize_config(bad_dim, settings)


class GovernanceResolutionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = config_settings.Settings()
        self.cfg = config_loader.normalize_config(_sample_config(), self.settings)
        assert self.cfg is not None
        self.catalog = from_config(self.cfg, self.settings)
        self.secret_default = ModelRef("alpha", "chat-a")

    def test_empty_defaults_and_fast_silent_fallback_and_deep_refusal(self) -> None:
        gov = default_governance()

        main_target = resolve_role(ROLE_CHAT, gov, self.catalog, self.secret_default)
        self.assertEqual(main_target.primary, TableEntry("alpha", "chat-a"))
        self.assertEqual(main_target.fallbacks, ())
        self.assertEqual(main_target.warnings, ())

        # 未配 fast 时静默回落 default，且 AI 服务角色不带 fallback
        mem_target = resolve_role(ROLE_MEMORY, gov, self.catalog, self.secret_default)
        self.assertEqual(mem_target.requested_table, CHAT_TABLE_FAST)
        self.assertEqual(mem_target.effective_table, CHAT_TABLE_DEFAULT)
        self.assertEqual(mem_target.primary, TableEntry("alpha", "chat-a"))
        self.assertEqual(mem_target.fallbacks, ())
        self.assertEqual(mem_target.warnings, ())

        # 未配 deep 时显式拒绝，绝不静默降级
        with self.assertRaises(ModelTargetUnavailableError):
            resolve_table(CHAT_TABLE_DEEP, gov, self.catalog, self.secret_default)

        # 未配 embedding 时显式拒绝
        with self.assertRaises(ModelTargetUnavailableError):
            resolve_role(ROLE_KNOWLEDGE_EMBED, gov, self.catalog, self.secret_default)

    def test_judge_has_independent_fast_default(self) -> None:
        gov = default_governance()
        self.assertEqual(gov.role(ROLE_JUDGE), RoleBinding.for_table(CHAT_TABLE_FAST))
        changed = gov.with_role(ROLE_JUDGE, RoleBinding.for_table(CHAT_TABLE_DEFAULT))
        self.assertEqual(changed.role(ROLE_TINY), RoleBinding.for_table(CHAT_TABLE_FAST))

    def test_agent_gets_cross_channel_fallbacks_while_ai_service_and_embedding_do_not(self) -> None:
        gov = (
            default_governance()
            .with_table(
                CHAT_TABLE_DEFAULT,
                [
                    TableEntry("alpha", "chat-a", "medium"),
                    TableEntry("beta", "chat-b", "high"),
                ],
            )
            .with_table(
                CHAT_TABLE_FAST,
                [
                    TableEntry("beta", "chat-b", "off"),
                    TableEntry("alpha", "chat-a", "low"),
                ],
            )
            .with_table(
                EMBED_TABLE_DEFAULT,
                [
                    TableEntry("alpha", "embed-a"),
                    TableEntry("beta", "embed-b"),
                ],
            )
        )

        # Agent 对话模型吃完整有序 fallback
        main_target = resolve_role(ROLE_CHAT, gov, self.catalog, self.secret_default)
        self.assertEqual(main_target.primary, TableEntry("alpha", "chat-a", "medium"))
        self.assertEqual(main_target.fallbacks, (TableEntry("beta", "chat-b", "high"),))

        # AI 服务角色（memory / tiny）恒无 fallback
        mem_target = resolve_role(ROLE_MEMORY, gov, self.catalog, self.secret_default)
        self.assertEqual(mem_target.primary, TableEntry("beta", "chat-b", "off"))
        self.assertEqual(mem_target.fallbacks, ())

        tiny_target = resolve_role(ROLE_TINY, gov, self.catalog, self.secret_default)
        self.assertEqual(tiny_target.primary, TableEntry("beta", "chat-b", "off"))
        self.assertEqual(tiny_target.fallbacks, ())

        # embedding 严禁跨模型 fallback
        emb_target = resolve_role(ROLE_KNOWLEDGE_EMBED, gov, self.catalog, self.secret_default)
        self.assertEqual(emb_target.primary, TableEntry("alpha", "embed-a"))
        self.assertEqual(emb_target.fallbacks, ())

    def test_kind_isolation_invalid_entry_promotion_and_dedup(self) -> None:
        gov = default_governance().with_table(
            CHAT_TABLE_DEFAULT,
            [
                TableEntry("missing", "gone"),
                TableEntry("alpha", "embed-a"),  # 跨种类混入，应跳过告警
                TableEntry("alpha", "chat-a"),
                TableEntry("alpha", "chat-a"),   # 重复去重
                TableEntry("beta", "chat-b"),
            ],
        )
        resolved = resolve_role(ROLE_CHAT, gov, self.catalog, self.secret_default)
        self.assertEqual(resolved.primary, TableEntry("alpha", "chat-a"))
        self.assertEqual(resolved.fallbacks, (TableEntry("beta", "chat-b"),))
        self.assertEqual(len(resolved.warnings), 3)

        # 禁止把 llm 种类的模型类型绑到 embedding 表，也禁止把 embedding 种类的模型类型绑到 llm 表
        with self.assertRaises(ValueError):
            gov.with_role(ROLE_CHAT, RoleBinding.for_table(EMBED_TABLE_DEFAULT))
        with self.assertRaises(ValueError):
            gov.with_role(ROLE_MEMORY_EMBED, RoleBinding.for_table(CHAT_TABLE_FAST))

    def test_revert_deep_bindings_and_audit_and_channel_attribution(self) -> None:
        gov = (
            default_governance()
            .with_table(
                CHAT_TABLE_DEEP,
                [
                    TableEntry("alpha", "chat-a", "high"),
                    TableEntry("beta", "chat-b", "xhigh"),
                    TableEntry("alpha", "shared-id"),
                    TableEntry("beta", "shared-id"),
                ],
            )
            .with_table(CHAT_TABLE_FAST, [TableEntry("beta", "chat-b")])
            .with_role(ROLE_CHAT, RoleBinding.for_table(CHAT_TABLE_DEEP))
        )

        deep_target = resolve_role(ROLE_CHAT, gov, self.catalog, self.secret_default)
        mem_target = resolve_role(ROLE_MEMORY, gov, self.catalog, self.secret_default)

        audits = audit_target(deep_target, self.catalog)
        self.assertTrue(any("不支持看图" in msg for msg in audits))
        self.assertTrue(any("上下文窗口" in msg for msg in audits))
        self.assertTrue(any("shared-id" in msg and "未定价" in msg for msg in audits))

        attr = build_channel_attribution(deep_target, mem_target)
        self.assertEqual(attr["channel"], "alpha")
        self.assertEqual(attr["role_channels"], {"model": "alpha", "memory_model": "beta"})
        self.assertEqual(attr["model_channels"]["chat-a"], "alpha")
        self.assertEqual(attr["model_channels"]["chat-b"], "beta")
        # 跨渠道同名模型必须显式标为 None，绝不按主序猜
        self.assertIsNone(attr["model_channels"]["shared-id"])

        reverted, affected = gov.with_table(CHAT_TABLE_DEEP, ()).revert_deep_bindings()
        self.assertEqual(affected, (ROLE_CHAT,))
        self.assertEqual(reverted.role(ROLE_CHAT), RoleBinding.for_table(CHAT_TABLE_DEFAULT))


class GovernanceSettingsPersistenceTest(unittest.TestCase):
    def test_toml_roundtrip_and_excluded_from_config_keys(self) -> None:
        gov = (
            default_governance()
            .with_table(
                CHAT_TABLE_FAST,
                [TableEntry("alpha", "chat-a", "off"), TableEntry("beta", "chat-b")],
            )
            .with_table(
                CHAT_TABLE_DEEP,
                [TableEntry("alpha", "chat-a", "high"), TableEntry("beta", "chat-b", "xhigh")],
            )
            .with_table(EMBED_TABLE_DEFAULT, [TableEntry("alpha", "embed-a")])
            .with_role(ROLE_CHAT, RoleBinding.for_entry(TableEntry("beta", "chat-b", "medium")))
        )
        base = config_settings.Settings()
        cloned = base.with_governance(gov)
        self.assertTrue(base.governance().is_default())
        self.assertFalse(cloned.governance().is_default())

        # 表与角色绑定绝不进入 /config 键表
        self.assertNotIn("model_tables", cloned.groups())
        self.assertNotIn("model_types", cloned.groups())

        with TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.toml"
            with patch.object(config_settings, "CONFIG_FILE", cfg_file):
                config_settings.save(cloned)
                reloaded = config_settings.load_settings()

        self.assertEqual(reloaded.warnings, [])
        self.assertEqual(reloaded.governance(), gov)

    def test_on_thinking_level_roundtrips_and_has_cli_label(self) -> None:
        from aaa.cli.commands.model import _THINKING_LABELS
        from aaa.model.governance import THINKING_LEVELS

        self.assertIn("on", THINKING_LEVELS)
        self.assertIn("ultra", THINKING_LEVELS)
        self.assertEqual(set(_THINKING_LABELS), set(THINKING_LEVELS))
        gov = (
            default_governance()
            .with_table(CHAT_TABLE_DEEP, [TableEntry("alpha", "chat-a", "on"), TableEntry("beta", "chat-b", "ultra")])
            .with_role(ROLE_CHAT, RoleBinding.for_entry(TableEntry("beta", "chat-b", "ultra")))
        )
        with TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.toml"
            with patch.object(config_settings, "CONFIG_FILE", cfg_file):
                config_settings.save(config_settings.Settings(governance=gov))
                reloaded = config_settings.load_settings()
        self.assertEqual(reloaded.warnings, [])
        self.assertEqual(reloaded.governance(), gov)

        from aaa.model.provider import describe_thinking_support

        self.assertEqual(describe_thinking_support("openai", "gpt-5.4", "ultra").params, {"reasoning_effort": "ultra"})
        self.assertEqual(
            describe_thinking_support("anthropic", "claude-opus-4-6", "ultra").params["thinking"]["budget_tokens"],
            65536,
        )
        self.assertEqual(describe_thinking_support("gemini", "gemini-3-pro", "ultra").params, {"thinking_level": "high"})
        self.assertEqual(
            describe_thinking_support("openai-completions", "gpt-5.4", "ultra").params,
            {"reasoning_effort": "ultra"},
        )

    def test_invalid_governance_toml_warns_and_falls_back(self) -> None:
        raw_tables = {
            "unknown_tier": [{"provider": "a", "model": "b"}],
            "fast": [{"provider": "a", "model": "b", "thinking": "bogus"}, {"provider": ""}],
            "embedding": [{"provider": "a", "model": "e", "thinking": "high"}],
        }
        raw_roles = {
            "ghost": "fast",
            "chat": "embedding",  # 跨种类非法绑定
            "memory": "no_such_table",
            "tiny": {"provider": "a"},  # 缺 model
        }
        gov, warnings = parse_governance(raw_tables, raw_roles)
        self.assertEqual(gov.table(CHAT_TABLE_FAST).entries, (TableEntry("a", "b", "default"),))
        self.assertEqual(gov.table(EMBED_TABLE_DEFAULT).entries, (TableEntry("a", "e", "default"),))
        self.assertEqual(gov.role(ROLE_CHAT), RoleBinding.for_table(CHAT_TABLE_DEFAULT))
        self.assertEqual(gov.role(ROLE_MEMORY), RoleBinding.for_table(CHAT_TABLE_FAST))
        self.assertEqual(gov.role(ROLE_TINY), RoleBinding.for_table(CHAT_TABLE_FAST))
        self.assertGreaterEqual(len(warnings), 6)

        gov, warnings = parse_governance({}, {"subagent": "fast"})
        self.assertEqual(warnings, [])
        self.assertEqual(gov.role(ROLE_CHAT), RoleBinding.for_table(CHAT_TABLE_DEFAULT))


class P2ChatWiringAndLedgerAttributionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = config_settings.Settings()
        raw = _sample_config()
        raw["providers"]["alpha"]["models"][0]["cost"] = {"input": 10.0, "output": 20.0}
        raw["providers"]["alpha"]["models"][1]["cost"] = {"input": 10.0, "output": 20.0}
        raw["providers"]["beta"]["models"][0]["cost"] = {"input": 1.0, "output": 2.0}
        raw["providers"]["beta"]["models"][1]["cost"] = {"input": 1.0, "output": 2.0}
        self.cfg = config_loader.normalize_config(raw, self.settings)
        assert self.cfg is not None
        self.catalog = from_config(self.cfg, self.settings)
        self.secret_default = ModelRef("alpha", "chat-a")

    def test_old_model_fallbacks_key_and_method_removed(self) -> None:
        self.assertNotIn("model.fallbacks", config_settings.BY_PATH)
        self.assertFalse(hasattr(self.catalog, "fallbacks"))

    def test_build_agent_cross_channel_fallbacks_and_separate_builtin_memory_model(self) -> None:
        from aaa.runtime.agent import build_agent

        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "sessions.db"
            with patch("aaa.runtime.agent.DB_FILE", db_path), patch("aaa.runtime.agent.DATA_DIR", Path(tmp)):
                agent = build_agent(
                    self.catalog,
                    "alpha",
                    "chat-a",
                    "read-only",
                    self.settings,
                    memory="builtin",
                    fallback_entries=(TableEntry("beta", "chat-b"),),
                    memory_entry=TableEntry("beta", "chat-b"),
                )
        self.assertEqual(agent.model.id, "chat-a")
        self.assertIsNotNone(agent.fallback_config)
        self.assertEqual([m.id for m in agent.fallback_config.on_error], ["chat-b"])
        self.assertIsNotNone(agent.memory_manager)
        self.assertEqual(agent.memory_manager.model.id, "chat-b")

    def test_delegation_tables_and_kind_and_empty_deep_rejection(self) -> None:
        import json

        from agno.run import RunContext

        from aaa.runtime.delegation import make_delegation_tools
        from aaa.runtime.delegation_registry import DelegationRegistry

        gov = (
            default_governance()
            .with_table(
                CHAT_TABLE_DEFAULT,
                [TableEntry("alpha", "chat-a"), TableEntry("beta", "chat-b")],
            )
            .with_table(CHAT_TABLE_FAST, [TableEntry("beta", "chat-b")])
        )
        with TemporaryDirectory() as tmp:
            registry = DelegationRegistry(Path(tmp) / "delegations")
            tools = make_delegation_tools(
                registry,
                self.catalog,
                self.catalog.refs(kind=MODEL_KIND_LLM),
                self.secret_default,
                lambda **kw: [],
                self.settings,
                governance=gov,
                secret_default_ref=self.secret_default,
            )
            by_name = {getattr(fn, "name", None) or fn.__name__: fn for fn in tools}
            ctx = RunContext(run_id="r1", session_id="s1", user_id="u1")

            listed = json.loads(by_name["list_delegations"](ctx))
            self.assertTrue(listed["tables"]["default"]["available"])
            self.assertEqual(listed["tables"]["default"]["fallbacks"], 1)
            self.assertTrue(listed["tables"]["fast"]["available"])
            self.assertFalse(listed["tables"]["deep"]["available"])
            self.assertNotIn("alpha/embed-a", listed["models"])

            # 接受表名 fast
            ok = json.loads(
                by_name["register_delegation"](
                    {
                        "entry": "worker",
                        "definitions": {
                            "worker": {
                                "kind": "agent",
                                "model": "fast",
                                "instructions": "do work",
                                "tools": [],
                            }
                        },
                    },
                    ctx,
                )
            )
            self.assertEqual(ok.get("ref"), "worker")

            # 拒绝空 deep 表
            bad_deep = json.loads(
                by_name["register_delegation"](
                    {
                        "entry": "heavy",
                        "definitions": {
                            "heavy": {
                                "kind": "agent",
                                "model": "deep",
                                "instructions": "deep work",
                                "tools": [],
                            }
                        },
                    },
                    ctx,
                )
            )
            self.assertIn("error", bad_deep)
            self.assertIn("deep", bad_deep["error"])

            # 拒绝 embedding 模型
            bad_emb = json.loads(
                by_name["register_delegation"](
                    {
                        "entry": "emb",
                        "definitions": {
                            "emb": {
                                "kind": "agent",
                                "model": "alpha/embed-a",
                                "instructions": "bad",
                                "tools": [],
                            }
                        },
                    },
                    ctx,
                )
            )
            self.assertIn("error", bad_emb)

    def test_usage_ledger_cross_channel_same_name_unpriced_and_memory_channel(self) -> None:
        import json
        import sqlite3

        from aaa.usage import ledger

        gov = (
            default_governance()
            .with_table(
                CHAT_TABLE_DEFAULT,
                [
                    TableEntry("alpha", "chat-a"),
                    TableEntry("beta", "chat-b"),
                ],
            )
            .with_table(
                CHAT_TABLE_DEEP,
                [
                    TableEntry("alpha", "shared-id"),
                    TableEntry("beta", "shared-id"),
                ],
            )
            .with_table(CHAT_TABLE_FAST, [TableEntry("beta", "chat-b")])
        )
        main_target = resolve_table(CHAT_TABLE_DEFAULT, gov, self.catalog, self.secret_default)
        mem_target = resolve_role(ROLE_MEMORY, gov, self.catalog, self.secret_default)
        ambig_target = resolve_table(CHAT_TABLE_DEEP, gov, self.catalog, self.secret_default)

        attr_normal = build_channel_attribution(main_target, mem_target)
        attr_ambig = build_channel_attribution(ambig_target, mem_target)

        with TemporaryDirectory() as tmp:
            sessions_db = Path(tmp) / "sessions.db"
            usage_db = Path(tmp) / "usage.db"
            conn = sqlite3.connect(str(sessions_db))
            conn.execute(
                "CREATE TABLE agno_runs (run_id TEXT, session_id TEXT, status TEXT, "
                "created_at INTEGER, updated_at INTEGER, run_data TEXT)"
            )
            # Run 1：主对话从 alpha/chat-a 跨渠道 fallback 到 beta/chat-b，同时内置记忆在 beta/chat-b
            run1_data = {
                "metadata": attr_normal,
                "metrics": {
                    "details": {
                        "model": [
                            {"id": "chat-a", "input_tokens": 1_000_000, "output_tokens": 0},
                            {"id": "chat-b", "input_tokens": 1_000_000, "output_tokens": 0},
                        ],
                        "memory_model": [
                            {"id": "chat-b", "input_tokens": 1_000_000, "output_tokens": 0},
                        ],
                    }
                },
            }
            # Run 2：跨渠道同名不同价（alpha/shared-id 与 beta/shared-id），未知不猜 -> 必须记未定价
            run2_data = {
                "metadata": attr_ambig,
                "metrics": {
                    "details": {
                        "model": [
                            {"id": "shared-id", "input_tokens": 1_000_000, "output_tokens": 0},
                        ],
                    }
                },
            }
            conn.execute(
                "INSERT INTO agno_runs VALUES (?, ?, ?, ?, ?, ?)",
                ("r1", "s1", "COMPLETED", 1000, 1000, json.dumps(run1_data)),
            )
            conn.execute(
                "INSERT INTO agno_runs VALUES (?, ?, ?, ?, ?, ?)",
                ("r2", "s1", "COMPLETED", 1001, 1001, json.dumps(run2_data)),
            )
            conn.commit()
            conn.close()

            ledger.sync(self.catalog.cost, sessions_db, usage_db)

            uconn = sqlite3.connect(str(usage_db))
            rows = {
                (r[0], r[1]): (r[2], r[3], r[4])
                for r in uconn.execute(
                    "SELECT run_id, model_type, channel, model_id, cost_total FROM usage_events"
                ).fetchall()
            }
            uconn.close()

        self.assertEqual(rows[("r1", "model")], ("alpha", "chat-a", 10.0))
        self.assertEqual(rows[("r1", "model:2")], ("beta", "chat-b", 1.0))
        self.assertEqual(rows[("r1", "memory_model")], ("beta", "chat-b", 1.0))
        self.assertEqual(rows[("r2", "model")], (None, "shared-id", None))

    def test_stream_continue_carries_same_channel_attribution_as_stream_run(self) -> None:
        from aaa.cli.run import stream_continue, stream_run

        captured = []

        class StubAgent:
            def run(self, *args, **kwargs):
                captured.append(("run", kwargs.get("metadata")))
                return iter([])

            def continue_run(self, *args, **kwargs):
                captured.append(("continue", kwargs.get("metadata")))
                return iter([])

        attribution = {
            "channel": "alpha",
            "role_channels": {"model": "alpha", "memory_model": "beta"},
            "model_channels": {"chat-a": "alpha", "chat-b": "beta"},
        }
        stream_run(StubAgent(), "hi", "s1", channel="alpha", attribution=attribution)
        stream_continue(StubAgent(), "s1", "r0", regenerate=True, channel="alpha", attribution=attribution)
        stream_continue(StubAgent(), "s1", "r0", input="edited", fork=True, channel="alpha", attribution=attribution)

        self.assertEqual(len(captured), 3)
        for _, meta in captured:
            self.assertEqual(meta["channel"], "alpha")
            self.assertEqual(meta["role_channels"], {"model": "alpha", "memory_model": "beta"})
            self.assertEqual(meta["model_channels"], {"chat-a": "alpha", "chat-b": "beta"})

    def test_agno_real_fallback_e2e_ledger_attribution_and_same_name_unpriced(self) -> None:
        """离线端到端：真 Agno Agent 主模型失败 -> 备用模型成功 -> 读取原生 SQLite run -> 核对账本渠道与金额。"""
        import sqlite3

        from agno.agent import Agent
        from agno.db.sqlite import SqliteDb
        from agno.exceptions import ModelProviderError
        from agno.metrics import MessageMetrics
        from agno.models.response import ModelResponse
        from fixtures import FakeModel

        from aaa.cli.run import stream_run
        from aaa.usage import ledger

        class ScriptedStubModel(FakeModel):
            def __init__(self, model_id: str, *, error: Exception | None = None, reply: str = "ok") -> None:
                super().__init__([
                    ModelResponse(
                        content=reply,
                        response_usage=MessageMetrics(input_tokens=1_000_000, output_tokens=0),
                    )
                ])
                self.id = model_id
                self._error = error

            def invoke(self, **kwargs):
                if self._error is not None:
                    raise self._error
                return super().invoke(**kwargs)

        gov = (
            default_governance()
            .with_table(
                CHAT_TABLE_DEFAULT,
                [TableEntry("alpha", "chat-a"), TableEntry("beta", "chat-b")],
            )
            .with_table(
                CHAT_TABLE_DEEP,
                [TableEntry("alpha", "shared-id"), TableEntry("beta", "shared-id")],
            )
        )
        t_cross = resolve_table(CHAT_TABLE_DEFAULT, gov, self.catalog, self.secret_default)
        t_same = resolve_table(CHAT_TABLE_DEEP, gov, self.catalog, self.secret_default)

        with TemporaryDirectory() as tmp:
            sessions_db = Path(tmp) / "sessions.db"
            usage_db = Path(tmp) / "usage.db"
            db = SqliteDb(db_file=str(sessions_db))

            # 场景 1：跨渠道不同名，alpha/chat-a 失败 -> Agno 原生切换到 beta/chat-b 成功
            primary_fail = ScriptedStubModel(
                "chat-a", error=ModelProviderError("rate limited", model_name="Alpha", model_id="chat-a")
            )
            backup_ok = ScriptedStubModel("chat-b", reply="from-beta")
            agent1 = Agent(
                model=primary_fail,
                fallback_models=[backup_ok],
                db=db,
                telemetry=False,
            )
            attr1 = build_channel_attribution(t_cross, None)
            summary1 = stream_run(
                agent1, "hello", "sess-e2e-1", channel="alpha", attribution=attr1
            )
            self.assertEqual(summary1.get("content"), "from-beta")
            self.assertFalse(summary1.get("error"))

            # 场景 2：跨渠道同名不同价，alpha/shared-id 失败 -> beta/shared-id 成功 -> 账本未知不猜记未定价
            same_fail = ScriptedStubModel(
                "shared-id", error=ModelProviderError("timeout", model_name="Alpha", model_id="shared-id")
            )
            same_ok = ScriptedStubModel("shared-id", reply="from-beta-shared")
            agent2 = Agent(
                model=same_fail,
                fallback_models=[same_ok],
                db=db,
                telemetry=False,
            )
            attr2 = build_channel_attribution(t_same, None)
            summary2 = stream_run(
                agent2, "hello2", "sess-e2e-2", channel="alpha", attribution=attr2
            )
            self.assertEqual(summary2.get("content"), "from-beta-shared")
            self.assertFalse(summary2.get("error"))

            # 从 Agno 真实写入的 agno_runs 同步至 usage.db，核对实际入账渠道与金额
            db.db_engine.dispose()
            ledger.sync(self.catalog.cost, sessions_db, usage_db)
            uconn = sqlite3.connect(str(usage_db))
            rows = {
                r[0]: (r[1], r[2], r[3], r[4])
                for r in uconn.execute(
                    "SELECT session_id, channel, model_id, input_tokens, cost_total FROM usage_events"
                ).fetchall()
            }
            uconn.close()

        self.assertEqual(rows["sess-e2e-1"], ("beta", "chat-b", 1_000_000, 1.0))
        self.assertEqual(rows["sess-e2e-2"], (None, "shared-id", 1_000_000, None))


class P3EmbeddingAndExternalMemoryOptInTest(unittest.TestCase):
    def test_external_memory_never_leaks_credentials_to_kwargs_or_unopted_plugins(self) -> None:
        from aaa.memory import HostChatModel, HostEmbedModel, HostModels, get_engine

        host_models = HostModels(
            chat=HostChatModel("alpha", "chat-a", "openai", "https://a/v1", "SECRET-KEY"),
            embed=HostEmbedModel("beta", "bge-m3", "openai-completions", "https://b/v1", "SECRET-EMB", 1024),
        )
        with TemporaryDirectory() as tmp:
            engines = Path(tmp) / "engines"
            engines.mkdir()
            # 1) 仅带 **kwargs 但未显式 opt-in 的插件：绝不能收到 host_models
            (engines / "greedy.py").write_text(
                "class _E:\n"
                "    def __init__(self, data_dir, **kwargs):\n"
                "        self.received = dict(kwargs)\n"
                "    def recall(self, q): return []\n"
                "ENGINE = _E\n",
                encoding="utf-8",
            )
            # 2) 标了 accepts_host_models 但只有 **kwargs（无具名参数 host_models）：同样拒绝交付
            (engines / "kwargs_only.py").write_text(
                "def ENGINE(data_dir, **kwargs):\n"
                "    class _E:\n"
                "        received = dict(kwargs)\n"
                "        def recall(self, q): return []\n"
                "    return _E()\n"
                "ENGINE.accepts_host_models = True\n",
                encoding="utf-8",
            )
            # 3) 双重显式 opt-in（标记 + 具名参数 host_models）：正常接收
            (engines / "opted.py").write_text(
                "def ENGINE(data_dir, *, host_models=None):\n"
                "    class _E:\n"
                "        received = host_models\n"
                "        def recall(self, q): return []\n"
                "    return _E()\n"
                "ENGINE.accepts_host_models = True\n",
                encoding="utf-8",
            )

            e1 = get_engine("greedy", Path(tmp) / "data", extra_dir=engines, host_models=host_models)
            e2 = get_engine("kwargs_only", Path(tmp) / "data", extra_dir=engines, host_models=host_models)
            e3 = get_engine("opted", Path(tmp) / "data", extra_dir=engines, host_models=host_models)

        self.assertEqual(e1.received, {})
        self.assertEqual(e2.received, {})
        self.assertEqual(e3.received, host_models)

    def test_miniviking_host_chat_and_embed_compatibility_and_explicit_priority(self) -> None:
        from aaa.memory import HostChatModel, HostEmbedModel
        from miniviking.config import EmbeddingSettings, LLMSettings
        from miniviking.embed import build_embedder
        from miniviking.llm import resolve as resolve_mv_llm

        # 显式独立配置永远高于宿主模型
        explicit = LLMSettings(inherit=True, base_url="https://own/v1", model="own-m", api_key="own-k")
        host_ok = HostChatModel("alpha", "chat-a", "openai", "https://a/v1", "k-a")
        cfg = resolve_mv_llm(explicit, host_chat=host_ok)
        assert cfg is not None
        self.assertEqual(cfg.model, "own-m")

        # inherit=True 消费兼容宿主模型
        inherited = resolve_mv_llm(LLMSettings(inherit=True), host_chat=host_ok)
        assert inherited is not None
        self.assertEqual(inherited.provider, "alpha")
        self.assertEqual(inherited.model, "chat-a")

        # 宿主提供原生 anthropic/gemini 协议 -> 显式降级为 None（机械摘要），不拿原生 Key 调 OpenAI SDK
        host_anthropic = HostChatModel("ant", "claude-sonnet", "anthropic", "https://api.anthropic.com", "k-ant")
        self.assertIsNone(resolve_mv_llm(LLMSettings(inherit=True), host_chat=host_anthropic))

        # 嵌入 provider=host：兼容协议带 provider 隔离名；不兼容协议降级 None
        with TemporaryDirectory() as tmp:
            host_emb_ok = HostEmbedModel("sf", "bge-m3", "siliconflow", "https://sf/v1", "k-sf", 1024)
            host_emb_b = HostEmbedModel("alt", "bge-m3", "openai-completions", "https://alt/v1", "k-alt", 1024)
            emb_a = build_embedder(EmbeddingSettings(provider="host"), Path(tmp), host_embed=host_emb_ok)
            emb_b = build_embedder(EmbeddingSettings(provider="host"), Path(tmp), host_embed=host_emb_b)
            assert emb_a is not None and emb_b is not None
            self.assertNotEqual(emb_a.name(), emb_b.name())
            self.assertEqual(emb_a.name(), "host:sf/bge-m3")
            self.assertEqual(emb_b.name(), "host:alt/bge-m3")

            host_emb_gemini = HostEmbedModel("gem", "text-embedding-004", "gemini", "https://gem", "k-g", 768)
            self.assertIsNone(
                build_embedder(EmbeddingSettings(provider="host"), Path(tmp), host_embed=host_emb_gemini)
            )


class P4ThinkingRequestPayloadTest(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = config_settings.Settings()

    def _build_and_params(self, api: str, model_id: str, thinking: str, *, max_tokens=None):
        from aaa.model.provider import Channel, ChannelModel, build_model

        ch = Channel(
            id=api,
            api=api,
            base_url="https://api.example/v1",
            api_key="test-key",
            models=(ChannelModel(id=model_id, context_window=128_000, max_tokens=max_tokens),),
        )
        m = build_model(ch, ch.models[0], self.settings, max_tokens=max_tokens, thinking=thinking)
        return m, m.get_request_params()

    def test_default_is_zero_injection_across_protocols(self) -> None:
        _, oa = self._build_and_params("openai", "gpt-5", "default")
        self.assertNotIn("reasoning_effort", oa)

        _, cl = self._build_and_params("anthropic", "claude-sonnet-4-5", "default")
        self.assertNotIn("thinking", cl)

        _, gm = self._build_and_params("gemini", "gemini-3-pro", "default")
        self.assertEqual(gm, {})

        from agno.models.dashscope import DashScope

        _, ds = self._build_and_params("dashscope", "qwen3-max", "default")
        self.assertEqual(ds, DashScope(id="qwen3-max", api_key="test-key").get_request_params())

    def test_verified_protocols_emit_expected_actual_request_payloads(self) -> None:
        from aaa.model.provider import describe_thinking_support

        # OpenAI
        _, p = self._build_and_params("openai", "gpt-6-sol", "xhigh")
        self.assertEqual(p.get("reasoning_effort"), "xhigh")
        _, p_off = self._build_and_params("openai", "gpt-6-sol", "off")
        self.assertEqual(p_off.get("reasoning_effort"), "none")
        _, p_on = self._build_and_params("openai", "gpt-6-sol", "on")
        self.assertEqual(p_on.get("reasoning_effort"), "medium")
        self.assertIsNotNone(describe_thinking_support("openai", "gpt-6-sol", "on").note)

        # DeepSeek
        _, ds_off = self._build_and_params("deepseek", "deepseek-v4-flash", "off")
        self.assertEqual(ds_off.get("extra_body", {}).get("thinking"), {"type": "disabled"})
        self.assertNotIn("reasoning_effort", ds_off)
        _, ds_high = self._build_and_params("deepseek", "deepseek-v4-flash", "high")
        self.assertEqual(ds_high.get("extra_body", {}).get("thinking"), {"type": "enabled"})
        self.assertEqual(ds_high.get("reasoning_effort"), "high")
        _, ds_on = self._build_and_params("deepseek", "deepseek-v4-flash", "on")
        self.assertEqual(ds_on.get("extra_body", {}).get("thinking"), {"type": "enabled"})
        self.assertNotIn("reasoning_effort", ds_on)

        # Anthropic (自动保证 max_tokens > budget_tokens；非思考模型零注入且 supported=False)
        _, cl_off = self._build_and_params("anthropic", "claude-sonnet-4-5", "off")
        self.assertEqual(cl_off.get("thinking"), {"type": "disabled"})
        _, cl_high = self._build_and_params("anthropic", "claude-sonnet-4-5", "high", max_tokens=4096)
        self.assertEqual(cl_high.get("thinking"), {"type": "enabled", "budget_tokens": 16384})
        self.assertGreater(cl_high.get("max_tokens", 0), 16384)
        _, cl_on = self._build_and_params("anthropic", "claude-sonnet-4-5", "on", max_tokens=4096)
        self.assertEqual(cl_on.get("thinking"), {"type": "enabled", "budget_tokens": 4096})
        self.assertGreater(cl_on.get("max_tokens", 0), 4096)
        self.assertIsNotNone(describe_thinking_support("anthropic", "claude-sonnet-4-5", "on").note)
        non_think = describe_thinking_support("anthropic", "claude-3-5-haiku-latest", "high")
        self.assertFalse(non_think.supported)
        self.assertEqual(non_think.params, {})

        # DashScope
        _, q_off = self._build_and_params("dashscope", "qwen3-max", "off")
        self.assertEqual(q_off.get("extra_body"), {"enable_thinking": False})
        _, q_med = self._build_and_params("dashscope", "qwen3-max", "medium")
        self.assertEqual(q_med.get("extra_body"), {"enable_thinking": True, "thinking_budget": 4096})
        _, q_on = self._build_and_params("dashscope", "qwen3-max", "on")
        self.assertEqual(q_on.get("extra_body"), {"enable_thinking": True})

        # MoonShot（纯开关协议）
        ms_sup = describe_thinking_support("moonshot", "kimi-k2", "high")
        self.assertTrue(ms_sup.supported)
        self.assertIsNotNone(ms_sup.note)
        _, ms_on = self._build_and_params("moonshot", "kimi-k2", "high")
        self.assertEqual(ms_on.get("extra_body"), {"thinking": {"type": "enabled"}})
        _, ms_off = self._build_and_params("moonshot", "kimi-k2", "off")
        self.assertEqual(ms_off.get("extra_body"), {"thinking": {"type": "disabled"}})
        _, ms_on_level = self._build_and_params("moonshot", "kimi-k2", "on")
        self.assertEqual(ms_on_level.get("extra_body"), {"thinking": {"type": "enabled"}})

        # Gemini 代际区分：2.5 用 thinking_budget，3/4 用 thinking_level，旧代零注入且 supported=False
        _, g25 = self._build_and_params("gemini", "gemini-2.5-pro", "high")
        self.assertEqual(g25["config"].thinking_config.thinking_budget, 16384)
        _, g25_off = self._build_and_params("gemini", "gemini-2.5-flash", "off")
        self.assertEqual(g25_off["config"].thinking_config.thinking_budget, 0)
        _, g25_on = self._build_and_params("gemini", "gemini-2.5-pro", "on")
        self.assertEqual(g25_on["config"].thinking_config.thinking_budget, -1)
        _, g4 = self._build_and_params("gemini", "gemini-4-neon", "xhigh")
        self.assertEqual(str(g4["config"].thinking_config.thinking_level).lower().split(".")[-1], "high")
        _, g4_on = self._build_and_params("gemini", "gemini-4-neon", "on")
        self.assertEqual(str(g4_on["config"].thinking_config.thinking_level).lower().split(".")[-1], "medium")
        g4_sup = describe_thinking_support("gemini", "gemini-4-neon", "xhigh")
        self.assertTrue(g4_sup.supported)
        self.assertIsNotNone(g4_sup.note)
        g15_sup = describe_thinking_support("gemini", "gemini-1.5-pro", "high")
        self.assertFalse(g15_sup.supported)
        self.assertEqual(g15_sup.params, {})

        # 兼容端点不承诺全档支持（supported=False + 明确风险提示），显式配非默认时仍透传标准参数
        compat_sup = describe_thinking_support("glm", "glm-5.4", "xhigh")
        self.assertFalse(compat_sup.supported)
        self.assertIn("400", compat_sup.note or "")
        _, glm_off = self._build_and_params("glm", "glm-5.4", "off")
        self.assertEqual(glm_off.get("extra_body"), {"thinking": {"type": "disabled"}})
        compat_on = describe_thinking_support("openai-completions", "minicpm", "on")
        self.assertEqual(compat_on.params, {"reasoning_effort": "on"})
        _, lms_on = self._build_and_params("openai-completions", "minicpm", "on")
        self.assertEqual(lms_on.get("reasoning_effort"), "on")


class P5CliControlSurfaceAndAtomicSaveTest(unittest.TestCase):
    def _make_state(self, tmp: Path, gov=None):
        from aaa.cli import state as state_mod

        cfg = config_loader.normalize_config(_sample_config(), config_settings.Settings())
        assert cfg is not None
        settings = config_settings.Settings(governance=gov)
        cfg_file = tmp / "config.toml"
        sec_file = tmp / "secret.yaml"
        db_file = tmp / "sessions.db"

        p1 = patch.object(config_settings, "CONFIG_FILE", cfg_file)
        p2 = patch.object(config_loader, "SECRET_FILE", sec_file)
        p3 = patch.object(config_loader, "HOME_DIR", tmp)
        p4 = patch("aaa.runtime.agent.DB_FILE", db_file)
        p5 = patch("aaa.runtime.agent.DATA_DIR", tmp)
        p6 = patch.object(state_mod, "DELEGATIONS_DIR", tmp / "delegations")
        for p in (p1, p2, p3, p4, p5, p6):
            p.start()
            self.addCleanup(p.stop)
        config_loader.save_config(cfg)
        config_settings.save(settings)
        return state_mod.AppState.start(cfg, settings), cfg_file, sec_file

    def test_model_types_lists_six_bindings_and_edits_judge(self) -> None:
        from contextlib import redirect_stdout
        from io import StringIO

        from aaa.cli.commands.dispatch import handle_command

        with TemporaryDirectory() as tmp:
            state, _, _ = self._make_state(Path(tmp))
            with redirect_stdout(out := StringIO()):
                self.assertTrue(handle_command(state, "/model types show"))
            for name in ("chat", "judge", "memory", "tiny", "knowledge_embed", "memory_embed"):
                self.assertRegex(out.getvalue(), rf"(?m)^\s+{name}\s+")
            self.assertNotRegex(out.getvalue(), r"(?m)^\s+subagent\s+")
            with patch("aaa.cli.commands.model._menu", return_value=("table", "default")):
                handle_command(state, "/model types judge")
            self.assertEqual(config_settings.load_settings().governance().role("judge"),
                             RoleBinding.for_table("default"))

    def test_validate_before_save_leaves_disk_and_state_untouched_on_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            state, cfg_file, sec_file = self._make_state(Path(tmp))
            before_toml = cfg_file.read_text(encoding="utf-8")
            before_sec = sec_file.read_text(encoding="utf-8")
            before_runnable = state.runnable

            # 1) apply_governance 试构失败：绝不写盘，原状态不变
            bad_gov = state.settings.governance().with_table(
                CHAT_TABLE_DEFAULT, [TableEntry("beta", "chat-b")]
            )
            with patch.object(state, "_build_runnable_for", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    state.apply_governance(bad_gov)
            self.assertEqual(cfg_file.read_text(encoding="utf-8"), before_toml)
            self.assertIs(state.runnable, before_runnable)
            self.assertEqual(state.provider, "alpha")

            # 2) /provide apply_config 试构失败：绝不写 secret.yaml，原状态不变
            updated_cfg = dict(state.config)
            updated_cfg["default"] = {"provider": "beta", "model": "chat-b"}
            with patch.object(state, "_build_runnable_for", side_effect=RuntimeError("boom2")):
                with self.assertRaises(RuntimeError):
                    state.apply_config(updated_cfg, persist_secret=True)
            self.assertEqual(sec_file.read_text(encoding="utf-8"), before_sec)
            self.assertIs(state.runnable, before_runnable)
            self.assertEqual(state.provider, "alpha")

    def test_indirect_table_rebuild_and_clear_active_deep_and_provide_channel_delete(self) -> None:
        with TemporaryDirectory() as tmp:
            # 场景 A：main 绑空 fast（实际回落 default），修改 default 表必须触发重建
            gov_fast = default_governance().with_role(ROLE_CHAT, RoleBinding.for_table(CHAT_TABLE_FAST))
            state, cfg_file, _ = self._make_state(Path(tmp), gov=gov_fast)
            self.assertEqual(state.provider, "alpha")
            res = state.apply_governance(
                state.settings.governance().with_table(CHAT_TABLE_DEFAULT, [TableEntry("beta", "chat-b")])
            )
            self.assertTrue(res["rebuilt"])
            self.assertEqual(state.provider, "beta")
            self.assertEqual(state.model_id, "chat-b")

            # 场景 B：切换到已配 deep 后，清空 deep 表 -> 允许清空并自动退回 default
            gov_deep = (
                state.settings.governance()
                .with_table(CHAT_TABLE_DEEP, [TableEntry("alpha", "chat-a", "high")])
                .with_role(ROLE_CHAT, RoleBinding.for_table(CHAT_TABLE_DEEP))
            )
            state.apply_governance(gov_deep)
            self.assertEqual(state.status_model_label(), "deep:chat-a(high)")

            cleared = state.apply_governance(state.settings.governance().with_table(CHAT_TABLE_DEEP, ()))
            self.assertEqual(cleared["reverted_deep"], (ROLE_CHAT,))
            self.assertEqual(state.settings.governance().role(ROLE_CHAT), RoleBinding.for_table(CHAT_TABLE_DEFAULT))
            self.assertEqual(state.provider, "beta")

            # 场景 C：/provide 删除了持有在用 deep 唯一模型的渠道 -> deep 角色安全退回 default 并落盘
            state.apply_governance(
                state.settings.governance()
                .with_table(CHAT_TABLE_DEFAULT, [TableEntry("alpha", "chat-a")])
                .with_table(CHAT_TABLE_DEEP, [TableEntry("beta", "chat-b", "xhigh")])
                .with_role(ROLE_CHAT, RoleBinding.for_table(CHAT_TABLE_DEEP))
            )
            self.assertEqual(state.provider, "beta")
            only_alpha = {
                "version": 2,
                "default": {"provider": "alpha", "model": "chat-a"},
                "enabled_models": [],
                "providers": {"alpha": state.config["providers"]["alpha"]},
            }
            notes = state.apply_config(only_alpha, persist_secret=True)
            self.assertTrue(any("deep" in n and "default" in n for n in notes))
            self.assertEqual(state.provider, "alpha")
            self.assertEqual(state.settings.governance().role(ROLE_CHAT), RoleBinding.for_table(CHAT_TABLE_DEFAULT))
            reloaded = config_settings.load_settings()
            self.assertEqual(reloaded.governance().role(ROLE_CHAT), RoleBinding.for_table(CHAT_TABLE_DEFAULT))

    def test_provide_keeps_valid_main_binding_and_model_persists_across_restarts(self) -> None:
        from aaa.cli.app import apply_options
        from aaa.cli.args import Options
        from aaa.cli.commands.dispatch import handle_command
        from aaa.cli.ui import COMMANDS, ICONS

        # 确认 /models 已彻底移除，不留兼容别名
        self.assertNotIn("/models", [c for c, *_ in COMMANDS])
        self.assertNotIn("/models", ICONS)

        with TemporaryDirectory() as tmp:
            gov = default_governance().with_table(
                CHAT_TABLE_DEFAULT, [TableEntry("alpha", "chat-a"), TableEntry("beta", "chat-b")]
            )
            state, cfg_file, _ = self._make_state(Path(tmp), gov=gov)
            self.assertFalse(handle_command(state, "/models"))

            # /model beta/chat-b high 持久化更新 chat 类型，但不改动 default 表
            handle_command(state, "/model beta/chat-b high")
            self.assertEqual(state.provider, "beta")
            self.assertEqual(state.status_model_label(), "chat-b(high)")
            reloaded = config_settings.load_settings()
            self.assertEqual(
                reloaded.governance().role(ROLE_CHAT),
                RoleBinding.for_entry(TableEntry("beta", "chat-b", "high")),
            )
            self.assertEqual(
                reloaded.governance().table(CHAT_TABLE_DEFAULT).entries,
                (TableEntry("alpha", "chat-a"), TableEntry("beta", "chat-b")),
            )

            # /provide 保存后若原 main 绑定仍有效，绝不硬拽回 secret.yaml 默认模型
            state.apply_config(dict(state.config), persist_secret=True)
            self.assertEqual(state.provider, "beta")
            self.assertEqual(state.model_id, "chat-b")

            # --model default 为单次覆盖，不改写 config.toml 里的 main 角色
            apply_options(state, Options(model="default"))
            self.assertEqual(state.provider, "alpha")
            self.assertEqual(state.status_model_label(), "default:chat-a")
            self.assertEqual(
                config_settings.load_settings().governance().role(ROLE_CHAT),
                RoleBinding.for_entry(TableEntry("beta", "chat-b", "high")),
            )

            # --model deep 未配置时退出码 2
            with self.assertRaises(SystemExit) as caught:
                apply_options(state, Options(model="deep"))
            self.assertEqual(caught.exception.code, 2)

    def test_cli_model_colon_id_not_mis_split(self) -> None:
        from aaa.cli.app import _parse_cli_model_arg

        raw = _sample_config()
        raw["providers"]["ollama"] = {
            "name": "Ollama",
            "api": "openai-completions",
            "base_url": "http://localhost:11434/v1",
            "api_key": "local",
            "models": [{"id": "qwen3:32b", "context_window": 40960}],
        }
        cfg = config_loader.normalize_config(raw, config_settings.Settings())
        assert cfg is not None
        cat = from_config(cfg, config_settings.Settings())

        res, thinking = _parse_cli_model_arg(cat, "ollama/qwen3:32b")
        self.assertIsInstance(res, Resolved)
        self.assertEqual(res.ref, ModelRef("ollama", "qwen3:32b"))
        self.assertEqual(thinking, "default")

        res2, thinking2 = _parse_cli_model_arg(cat, "ollama/qwen3:32b:high")
        self.assertIsInstance(res2, Resolved)
        self.assertEqual(res2.ref, ModelRef("ollama", "qwen3:32b"))
        self.assertEqual(thinking2, "high")

    def test_clear_deep_table_takes_effect_for_delegations_without_rebuilding_main_agent(self) -> None:
        """清空委派可选的 deep 表时，不重建仍绑定 default 的主 Agent，但委派立即读到新配置。"""
        import json

        from agno.run.base import RunContext

        with TemporaryDirectory() as tmp:
            gov = (
                default_governance()
                .with_table(CHAT_TABLE_DEFAULT, [TableEntry("alpha", "chat-a")])
                .with_table(CHAT_TABLE_DEEP, [TableEntry("beta", "chat-b", "high")])
                .with_role(ROLE_CHAT, RoleBinding.for_table(CHAT_TABLE_DEFAULT))
            )
            state, _, _ = self._make_state(Path(tmp), gov=gov)
            original_runnable = state.runnable

            tool_map = {getattr(fn, "name", None) or fn.__name__: fn for fn in state.runnable.tools}
            list_fn = tool_map["list_delegations"]
            reg_fn = tool_map["register_delegation"]
            ctx = RunContext(run_id="r1", session_id="s1")

            before_info = json.loads(list_fn(ctx))
            self.assertTrue(before_info["tables"]["deep"]["available"])
            self.assertEqual(before_info["tables"]["deep"]["primary"], "beta/chat-b")

            # 清空委派可选的 deep 表 -> 主 Agent 仍走 default，不重建；委派立即识别 deep 不可用
            res = state.apply_governance(state.settings.governance().with_table(CHAT_TABLE_DEEP, ()))
            self.assertFalse(res["rebuilt"])
            self.assertIs(state.runnable, original_runnable)

            after_info = json.loads(list_fn(ctx))
            self.assertFalse(after_info["tables"]["deep"]["available"])
            reg_deep = json.loads(
                reg_fn(
                    {
                        "entry": "w",
                        "definitions": {
                            "w": {
                                "kind": "agent",
                                "model": "deep",
                                "instructions": "hi",
                                "tools": [],
                            }
                        },
                    },
                    ctx,
                )
            )
            self.assertIn("error", reg_deep)

    def test_write_failure_rolls_back_single_and_dual_file_saves(self) -> None:
        """单文件写盘失败不污染内存；双文件第二次写盘失败自动回滚第一步，回滚失败抛出明确部分写盘错误。"""
        from aaa.cli import state as state_mod
        from aaa.cli.state import PartialConfigSaveError

        with TemporaryDirectory() as tmp:
            gov = (
                default_governance()
                .with_table(CHAT_TABLE_DEFAULT, [TableEntry("alpha", "chat-a")])
                .with_table(CHAT_TABLE_DEEP, [TableEntry("beta", "chat-b", "high")])
                .with_role(ROLE_CHAT, RoleBinding.for_table(CHAT_TABLE_DEEP))
            )
            state, cfg_file, sec_file = self._make_state(Path(tmp), gov=gov)
            before_cfg = cfg_file.read_text(encoding="utf-8")
            before_sec = sec_file.read_text(encoding="utf-8")

            # 1) 单文件 /model 切表写盘失败：内存 settings 与运行态均不改变
            with patch.object(state_mod, "save", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    state.set_model_table(CHAT_TABLE_DEFAULT, persist=True)
            self.assertEqual(state.settings.governance().role(ROLE_CHAT), RoleBinding.for_table(CHAT_TABLE_DEEP))
            self.assertEqual(state.provider, "beta")
            self.assertEqual(cfg_file.read_text(encoding="utf-8"), before_cfg)

            # 2) 单文件 /model 直绑写盘失败：内存 settings 与运行态均不改变
            with patch.object(state_mod, "save", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    state.set_model("alpha", "chat-a", persist=True)
            self.assertEqual(state.settings.governance().role(ROLE_CHAT), RoleBinding.for_table(CHAT_TABLE_DEEP))
            self.assertEqual(state.provider, "beta")

            # 3) 单文件 apply_governance 写盘失败：内存 settings 与运行态均不改变
            with patch.object(state_mod, "save", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    state.apply_governance(state.settings.governance().with_table(CHAT_TABLE_DEEP, ()))
            self.assertEqual(state.settings.governance().role(ROLE_CHAT), RoleBinding.for_table(CHAT_TABLE_DEEP))
            self.assertEqual(len(state.settings.governance().table(CHAT_TABLE_DEEP).entries), 1)

            # 4) 双文件 /provide 删 beta 渠道触发 deep 回退：第一次写 secret.yaml 成功，第二次写 config.toml 失败 -> 自动回滚 secret.yaml
            only_alpha = {
                "version": 2,
                "default": {"provider": "alpha", "model": "chat-a"},
                "enabled_models": [],
                "providers": {"alpha": state.config["providers"]["alpha"]},
            }
            with patch.object(state_mod, "save", side_effect=OSError("toml write failed")):
                with self.assertRaises(RuntimeError) as caught:
                    state.apply_config(only_alpha, persist_secret=True)
            self.assertIn("已自动回滚", str(caught.exception))
            self.assertEqual(sec_file.read_text(encoding="utf-8"), before_sec)
            self.assertEqual(cfg_file.read_text(encoding="utf-8"), before_cfg)
            self.assertEqual(state.provider, "beta")
            self.assertEqual(state.settings.governance().role(ROLE_CHAT), RoleBinding.for_table(CHAT_TABLE_DEEP))

            # 5) 双文件第二步失败且回滚也失败 -> 明确抛出 PartialConfigSaveError，不谎报「配置未保存」
            real_save_config = state_mod.save_config
            calls = {"n": 0}

            def fail_on_rollback(cfg):
                calls["n"] += 1
                if calls["n"] == 1:
                    return real_save_config(cfg)
                raise OSError("rollback io error")

            with (
                patch.object(state_mod, "save_config", side_effect=fail_on_rollback),
                patch.object(state_mod, "save", side_effect=OSError("toml write failed")),
            ):
                with self.assertRaises(PartialConfigSaveError) as caught_partial:
                    state.apply_config(only_alpha, persist_secret=True)
            self.assertIn("已写入", str(caught_partial.exception))
            self.assertIn("回滚", str(caught_partial.exception))

    def test_apply_settings_rebuild_deep_fallback_and_non_rebuild_skips_rebuild(self) -> None:
        """apply_settings(rebuild=False) 不无故重建；rebuild=True 在 deep 失效时与治理变更一致安全退回 default。"""
        from aaa.cli import state as state_mod

        with TemporaryDirectory() as tmp:
            gov = (
                default_governance()
                .with_table(CHAT_TABLE_DEFAULT, [TableEntry("alpha", "chat-a")])
                .with_table(CHAT_TABLE_DEEP, [TableEntry("beta", "chat-b", "high")])
                .with_role(ROLE_CHAT, RoleBinding.for_table(CHAT_TABLE_DEEP))
            )
            state, _, _ = self._make_state(Path(tmp), gov=gov)
            before_catalog = state.catalog
            before_runnable = state.runnable
            state.context_tokens = 4321

            # 1) 纯非重建设置（如 ui.theme）走 rebuild=False：只写盘，不重建 Catalog/runnable，不动运行态
            state.settings.set("ui.theme", "neon")
            with (
                patch.object(state, "_build_runnable_for", side_effect=AssertionError("should not rebuild")),
                patch.object(state_mod, "from_config", side_effect=AssertionError("should not rebuild catalog")),
            ):
                state.apply_settings(rebuild=False)
            self.assertEqual(config_settings.load_settings().get("ui.theme"), "neon")
            self.assertIs(state.runnable, before_runnable)
            self.assertIs(state.catalog, before_catalog)
            self.assertEqual(state.context_tokens, 4321)
            self.assertEqual(state.settings.governance().role(ROLE_CHAT), RoleBinding.for_table(CHAT_TABLE_DEEP))

            # 2) rebuild=True 且在用 deep 已失效（对应渠道/模型不可用）：统一安全退回 default 并重建落盘
            state.config = {
                "version": 2,
                "default": {"provider": "alpha", "model": "chat-a"},
                "enabled_models": [],
                "providers": {"alpha": state.config["providers"]["alpha"]},
            }
            state.settings.set("model.default_context_window", 64_000)
            state.apply_settings(rebuild=True)

            self.assertEqual(state.settings.governance().role(ROLE_CHAT), RoleBinding.for_table(CHAT_TABLE_DEFAULT))
            reloaded = config_settings.load_settings()
            self.assertEqual(reloaded.governance().role(ROLE_CHAT), RoleBinding.for_table(CHAT_TABLE_DEFAULT))
            self.assertEqual(reloaded.get("model.default_context_window"), 64_000)
            self.assertEqual(state.provider, "alpha")
            self.assertEqual(state.model_id, "chat-a")
            self.assertIsNot(state.catalog, before_catalog)
            self.assertIsNot(state.runnable, before_runnable)
            self.assertIsNone(state.context_tokens)

    def test_apply_settings_write_and_build_failure_leaves_disk_and_memory_untouched(self) -> None:
        """apply_settings 在试构失败或写盘失败时零内存污染、不落盘，且不提前提交 deep 回退。"""
        from aaa.cli import state as state_mod

        with TemporaryDirectory() as tmp:
            gov = (
                default_governance()
                .with_table(CHAT_TABLE_DEFAULT, [TableEntry("alpha", "chat-a")])
                .with_table(CHAT_TABLE_DEEP, [TableEntry("beta", "chat-b", "high")])
                .with_role(ROLE_CHAT, RoleBinding.for_table(CHAT_TABLE_DEEP))
            )
            state, cfg_file, _ = self._make_state(Path(tmp), gov=gov)
            before_cfg = cfg_file.read_text(encoding="utf-8")
            before_catalog = state.catalog
            before_runnable = state.runnable
            before_target = state.active_main_target
            state.context_tokens = 999

            # 模拟 deep 失效场景，验证失败路径不会提前把内存中的 ROLE_CHAT 改成 default
            state.config = {
                "version": 2,
                "default": {"provider": "alpha", "model": "chat-a"},
                "enabled_models": [],
                "providers": {"alpha": state.config["providers"]["alpha"]},
            }
            state.settings.set("model.timeout", 180)

            # 1) 试构失败：绝不写盘，内存 catalog/runnable/target/governance/context_tokens 均不改变
            with patch.object(state, "_build_runnable_for", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    state.apply_settings(rebuild=True)
            self.assertEqual(cfg_file.read_text(encoding="utf-8"), before_cfg)
            self.assertEqual(state.settings.governance().role(ROLE_CHAT), RoleBinding.for_table(CHAT_TABLE_DEEP))
            self.assertIs(state.catalog, before_catalog)
            self.assertIs(state.runnable, before_runnable)
            self.assertIs(state.active_main_target, before_target)
            self.assertEqual(state.provider, "beta")
            self.assertEqual(state.model_id, "chat-b")
            self.assertEqual(state.context_tokens, 999)

            # 2) rebuild=True 写盘失败：磁盘与内存运行态及 governance 均零污染
            with patch.object(state_mod, "save", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    state.apply_settings(rebuild=True)
            self.assertEqual(cfg_file.read_text(encoding="utf-8"), before_cfg)
            self.assertEqual(state.settings.governance().role(ROLE_CHAT), RoleBinding.for_table(CHAT_TABLE_DEEP))
            self.assertIs(state.catalog, before_catalog)
            self.assertIs(state.runnable, before_runnable)
            self.assertIs(state.active_main_target, before_target)
            self.assertEqual(state.provider, "beta")
            self.assertEqual(state.model_id, "chat-b")
            self.assertEqual(state.context_tokens, 999)

            # 3) rebuild=False 写盘失败：磁盘与运行态同样零污染
            with patch.object(state_mod, "save", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    state.apply_settings(rebuild=False)
            self.assertEqual(cfg_file.read_text(encoding="utf-8"), before_cfg)
            self.assertEqual(state.settings.governance().role(ROLE_CHAT), RoleBinding.for_table(CHAT_TABLE_DEEP))
            self.assertIs(state.catalog, before_catalog)
            self.assertIs(state.runnable, before_runnable)
            self.assertEqual(state.context_tokens, 999)

    def test_cli_main_mode_json_empty_deep_emits_error_event_and_exits_2(self) -> None:
        """从 CLI main() 入口执行 --mode json --model deep 空表时，stdout 产出结构化 error 事件且退出码为 2。"""
        import io
        import json
        from contextlib import redirect_stderr, redirect_stdout

        from aaa.cli import app as app_mod
        from aaa.cli import state as state_mod

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = root / "config.toml"
            sec_file = root / "secret.yaml"
            raw = _sample_config()
            settings = config_settings.Settings()
            settings.set_governance(
                default_governance().with_table(CHAT_TABLE_DEFAULT, [TableEntry("alpha", "chat-a")])
            )
            with (
                patch.object(config_settings, "CONFIG_FILE", cfg_file),
                patch.object(config_loader, "SECRET_FILE", sec_file),
                patch.object(state_mod, "SKILLS_DIRS", ()),
            ):
                config_settings.save(settings)
                config_loader.save_config(raw)

                out = io.StringIO()
                err = io.StringIO()
                with (
                    patch("aaa.cli.app.legacy_layout_present", return_value=False),
                    patch("aaa.cli.app.instances_mod.ensure_default_agent"),
                    patch("aaa.cli.app.instances_mod.acquire_lock", return_value=None),
                    patch("aaa.cli.app.instances_mod.release_lock"),
                    patch("aaa.cli.app.setup_logging"),
                    patch("aaa.cli.app.trust_mod.ensure", return_value=frozenset()),
                    redirect_stdout(out),
                    redirect_stderr(err),
                ):
                    with self.assertRaises(SystemExit) as caught:
                        app_mod.main(["--mode", "json", "--model", "deep", "hello"])

            self.assertEqual(caught.exception.code, 2)
            lines = [line for line in out.getvalue().splitlines() if line.strip()]
            self.assertEqual(len(lines), 1, out.getvalue())
            event = json.loads(lines[0])
            self.assertEqual(event["type"], "error")
            self.assertEqual(event["error_type"], "ModelTargetUnavailableError")
            self.assertIn("deep", event["message"])
            self.assertIn("deep", err.getvalue())


if __name__ == "__main__":
    unittest.main()
