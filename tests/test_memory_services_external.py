"""第三方服务化记忆引擎：服务记录、HTTP/IPC 客户端、插件发现与 /memory service。"""

from __future__ import annotations

import contextlib
import datetime
import importlib
import io
import ipaddress
import json
import os
import shutil
import socket
import ssl
import struct
import sys
import tempfile
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from aaa.cli.commands import memory as memory_mod
from aaa.config import paths
from aaa.config.settings import Settings
from aaa.memory import (
    MemoryEngineError,
    MemoryHost,
    MemoryIdentity,
    engine_ids,
    get_engine,
    service_config,
    service_plugins,
)
from aaa.memory import registry as registry_mod
from aaa.memory.protocol import RecallQuery
from aaa.memory.service_external import (
    ServiceProtocolError,
    ServiceTransportError,
    ThirdPartyServiceClient,
)


class _RpcHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        server = self.server
        if self.path != "/v1/rpc":
            self._send(404, {"error": {"code": -32601, "message": "not found"}})
            return
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length)
        if server.token:
            auth = self.headers.get("Authorization")
            if auth != f"Bearer {server.token}":
                self._send(401, {"jsonrpc": "2.0", "id": None,
                                  "error": {"code": -32012, "message": "unauthorized",
                                            "data": {"category": "auth", "retryable": False}}})
                return
        try:
            request = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send(400, {"jsonrpc": "2.0", "id": None,
                              "error": {"code": -32700, "message": "bad json"}})
            return
        method = request.get("method")
        params = request.get("params") or {}
        server.calls.append((method, params))
        if method == "handshake":
            result = {
                "protocol": "aaa-memory-service", "protocol_version": 1,
                "server": {"name": "mock-memory", "version": "1.4.0"},
                "capabilities": list(server.capabilities),
                "limits": {"max_request_bytes": 1024 * 1024},
            }
        elif method == "recall":
            query = params.get("query") or {}
            result = [{
                "memory": f"hit:{query.get('text')}",
                "memory_id": "m1", "topics": ["t"], "updated_at": 10, "score": 0.5,
            }]
        elif method == "observe":
            key = (params.get("observation") or {}).get("idempotency_key")
            if key:
                if key in server.observe_keys:
                    result = None
                    self._finish(request, result)
                    return
                server.observe_keys.add(key)
            server.observed.append(params)
            result = None
        elif method == "read":
            result = {"entries": [{"memory": "entry", "memory_id": "m1", "topics": [],
                                   "updated_at": None, "score": None}], "total": 1}
        elif method == "tools":
            result = [{"name": "note", "description": "note", "parameters": {"type": "object"},
                       "read_only": True,
                       "requires_confirmation": bool(getattr(server, "tool_requires_confirmation", False))}]
        elif method == "call_tool":
            if params.get("name") == "fail":
                self._send(200, {"jsonrpc": "2.0", "id": request.get("id"),
                                 "error": {"code": -32013, "message": "no permission",
                                           "data": {"category": "permission", "retryable": False}}})
                return
            result = f"tool:{params.get('name')}:{params.get('arguments', {}).get('x')}"
        elif method == "prompt_block":
            result = "use memory carefully"
        elif method == "config_specs":
            result = [{"key": "limits.x", "section": "limits", "type": "int", "current": 1,
                       "minimum": 0, "maximum": 5, "choices": None,
                       "secret": False, "description": "x"}]
        elif method == "apply_config":
            server.applied.append(params.get("values"))
            result = None
        elif method == "health":
            result = {"status": "ok", "protocol_version": 1, "server": {"name": "mock-memory", "version": "1.4.0"}}
        elif method == "status":
            result = {"state": "ready", "protocol_version": 1, "server": {"name": "mock-memory", "version": "1.4.0"}}
        else:
            self._send(200, {"jsonrpc": "2.0", "id": request.get("id"),
                             "error": {"code": -32601, "message": "method not found"}})
            return
        self._finish(request, result)

    def _finish(self, request, result):
        self._send(200, {"jsonrpc": "2.0", "id": request.get("id"), "result": result})


def _tls_cert(directory: Path):
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except ImportError:
        return None
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([
                x509.DNSName("localhost"),
                x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
            ]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_file = directory / "cert.pem"
    key_file = directory / "key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ))
    return cert_file, key_file


class ExternalClientTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _RpcHandler)
        self.server.token = "topsecret"
        self.server.capabilities = [
            "recall", "observe", "read", "tools", "call_tool", "prompt_block",
            "config_specs", "apply_config", "health", "status",
        ]
        self.server.calls = []
        self.server.observed = []
        self.server.observe_keys = set()
        self.server.applied = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.record = {
            "endpoint": self.base, "auth": "bearer", "token": "topsecret",
            "account_id": "acct-x",
        }
        self.client = ThirdPartyServiceClient("mock", self.record)
        self.addCleanup(self._close)

    def _close(self):
        self.client.close()
        self.server.shutdown()
        self.server.server_close()

    def test_http_roundtrip_and_identity_override(self):
        ident = MemoryIdentity(user_id="alice", agent_id="worker", run_id="run-1")
        hits = self.client.recall(RecallQuery("hello", ident, limit=3))
        self.assertEqual([h.memory for h in hits], ["hit:hello"])
        self.assertEqual(self.server.calls[0][0], "handshake")
        recall_params = next(p for m, p in self.server.calls if m == "recall")
        self.assertEqual(recall_params["query"]["identity"]["account_id"], "acct-x")
        self.assertEqual(recall_params["query"]["identity"]["user_id"], "alice")
        self.assertEqual(recall_params["query"]["identity"]["agent_id"], "worker")

        self.client.observe(SimpleNamespace(query="q", answer="a", identity=ident))
        self.client.observe(SimpleNamespace(query="q", answer="a", identity=ident))
        self.assertEqual(len(self.server.observed), 1)
        self.assertEqual(self.server.observed[0]["observation"]["idempotency_key"], "run-1")

        entries, total = self.client.read(ident, limit=10, page=1)
        self.assertEqual((entries[0].memory, total), ("entry", 1))
        tools = self.client.tools()
        self.assertEqual(tools[0].name, "note")
        self.assertEqual(self.client.call_tool("note", {"x": 7}, ident), "tool:note:7")
        self.assertEqual(self.client.prompt_block(), "use memory carefully")
        specs = self.client.config_specs()
        self.assertEqual(specs[0]["key"], "limits.x")
        self.assertEqual(self.client.apply_config({"limits.x": 2}), "")
        self.assertEqual(self.server.applied, [{"limits.x": 2}])
        self.assertEqual(self.client.health()["status"], "ok")
        self.assertEqual(self.client.status()["state"], "ready")

    def test_auth_and_service_errors(self):
        bad = dict(self.record, token="wrong")
        with self.assertRaises(ServiceProtocolError) as ctx:
            ThirdPartyServiceClient("bad", bad)
        self.assertEqual(ctx.exception.code, -32012)
        ident = MemoryIdentity(user_id="alice", agent_id="worker")
        with self.assertRaises(ServiceProtocolError) as ctx:
            self.client.call_tool("fail", {}, ident)
        self.assertEqual(ctx.exception.code, -32013)

    def test_host_receives_confirmation_requirement_for_remote_tool(self):
        self.server.tool_requires_confirmation = True
        host = MemoryHost(self.client, "mock", Settings())
        self.addCleanup(host.close)
        self.assertEqual(host.confirm_tool_names(), frozenset({"note"}))
        self.assertIn("note", host.registered_confirm_names())
        self.assertEqual(
            host.call_tool("note", {"x": 7}, MemoryIdentity("alice", "worker")),
            "tool:note:7",
        )

    def test_https_verified_and_certificate_failure(self):
        tmp = Path(tempfile.mkdtemp(prefix="aaa-mem-tls-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        cert = _tls_cert(tmp)
        if cert is None:
            self.skipTest("cryptography 不可用，跳过本地 HTTPS 证书测试")
        cert_file, key_file = cert
        https_server = ThreadingHTTPServer(("127.0.0.1", 0), _RpcHandler)
        https_server.token = None
        https_server.capabilities = ["recall"]
        https_server.calls = []
        https_server.observed = []
        https_server.observe_keys = set()
        https_server.applied = []
        https_server.tool_requires_confirmation = False
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
        https_server.socket = ctx.wrap_socket(https_server.socket, server_side=True)
        thread = threading.Thread(target=https_server.serve_forever, daemon=True)
        thread.start()
        endpoint = f"https://127.0.0.1:{https_server.server_address[1]}"
        try:
            with self.assertRaises(ServiceTransportError):
                ThirdPartyServiceClient("tls-bad", {"endpoint": endpoint})
            original = ssl.create_default_context

            def trusted(*_args, **_kwargs):
                context = original(*_args, **_kwargs)
                context.load_verify_locations(cafile=str(cert_file))
                return context

            with mock.patch("aaa.memory.service_external.ssl.create_default_context", side_effect=trusted):
                client = ThirdPartyServiceClient("tls", {"endpoint": endpoint})
                try:
                    hits = client.recall(RecallQuery("tls", MemoryIdentity("alice", "worker"), 1))
                    self.assertEqual([h.memory for h in hits], ["hit:tls"])
                finally:
                    client.close()
        finally:
            https_server.shutdown()
            https_server.server_close()
            thread.join(timeout=2.0)

    def test_validate_rejects_insecure_remote_http_and_reserved_id(self):
        with self.assertRaises(service_config.ServiceConfigError):
            service_config.validate_service_record("svc", {"endpoint": "http://example.test"})
        with self.assertRaises(service_config.ServiceConfigError):
            service_config.validate_service_id("miniviking")
        self.assertEqual(
            service_config.validate_service_record(
                "svc", {"endpoint": "http://example.test", "insecure_http": True},
            )["insecure_http"],
            True,
        )
        with self.assertRaises(service_config.ServiceConfigError):
            service_config.validate_service_record(
                "svc", {"endpoint": "unix:///tmp/a.sock", "auth": "bearer", "token": "t"},
            )

    @unittest.skipUnless(os.name == "nt", "Windows named pipe test")
    def test_windows_named_pipe_service(self):
        from multiprocessing.connection import Listener

        name = f"aaa-mem-test-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        address = rf"\\.\pipe\{name}"
        listener = Listener(address, family="AF_PIPE", authkey=None)
        seen = []
        stop = threading.Event()

        def serve():
            try:
                conn = listener.accept()
                with conn:
                    while not stop.is_set():
                        try:
                            payload = conn.recv_bytes()
                        except EOFError:
                            break
                        req = json.loads(payload.decode("utf-8"))
                        seen.append(req["method"])
                        if req["method"] == "handshake":
                            result = {
                                "protocol": "aaa-memory-service", "protocol_version": 1,
                                "server": {"name": "pipe-mock", "version": "1"},
                                "capabilities": ["recall"],
                            }
                        else:
                            result = [{"memory": "pipe-hit", "memory_id": "p1"}]
                        conn.send_bytes(json.dumps(
                            {"jsonrpc": "2.0", "id": req.get("id"), "result": result},
                            ensure_ascii=False,
                        ).encode("utf-8"))
            except (OSError, EOFError):
                pass

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        client = None
        try:
            client = ThirdPartyServiceClient(
                "local", {"endpoint": f"npipe://./pipe/{name}"},
            )
            hits = client.recall(RecallQuery("x", MemoryIdentity("alice", "worker"), 1))
            self.assertEqual([h.memory for h in hits], ["pipe-hit"])
            self.assertEqual(seen, ["handshake", "recall"])
        finally:
            if client is not None:
                client.close()
            stop.set()
            try:
                listener.close()
            except OSError:
                pass
            thread.join(timeout=2.0)

    @unittest.skipIf(os.name == "nt", "POSIX unix socket test")
    def test_local_ipc_service(self):
        tmp = Path(tempfile.mkdtemp(prefix="aaa-mem-ipc-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        sock_path = tmp / "service.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(sock_path))
        listener.listen(2)
        self.addCleanup(listener.close)
        seen = []
        stop = threading.Event()

        def serve_one():
            try:
                conn, _ = listener.accept()
                with conn:
                    while not stop.is_set():
                        header = conn.recv(4)
                        if len(header) < 4:
                            break
                        size = struct.unpack("!I", header)[0]
                        body = b""
                        while len(body) < size:
                            chunk = conn.recv(size - len(body))
                            if not chunk:
                                break
                            body += chunk
                        req = json.loads(body.decode("utf-8"))
                        seen.append(req["method"])
                        if req["method"] == "handshake":
                            result = {
                                "protocol": "aaa-memory-service", "protocol_version": 1,
                                "server": {"name": "local-mock", "version": "1"},
                                "capabilities": ["recall"],
                            }
                        else:
                            result = [{"memory": "local-hit", "memory_id": "l1"}]
                        payload = json.dumps(
                            {"jsonrpc": "2.0", "id": req.get("id"), "result": result},
                            ensure_ascii=False,
                        ).encode("utf-8")
                        conn.sendall(struct.pack("!I", len(payload)) + payload)
            except OSError:
                pass

        thread = threading.Thread(target=serve_one, daemon=True)
        thread.start()
        client = ThirdPartyServiceClient("local", {"endpoint": f"unix://{sock_path}"})
        self.addCleanup(client.close)
        hits = client.recall(RecallQuery("x", MemoryIdentity("alice", "worker"), 1))
        self.assertEqual([h.memory for h in hits], ["local-hit"])
        self.assertEqual(seen, ["handshake", "recall"])
        stop.set()


class ServicePluginAndRegistryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aaa-mem-svcplg-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.base_home = self.tmp / "home"
        self.base_home.mkdir()
        self.config_file = self.base_home / "engine-client.toml"
        self.services_dir = self.base_home / "memory_services"
        self.services_dir.mkdir()
        self.engines_dir = self.tmp / "memory_engines"
        self.engines_dir.mkdir()
        self.p1 = mock.patch.object(paths, "ENGINE_CLIENT_FILE", self.config_file)
        self.p2 = mock.patch.object(paths, "MEMORY_SERVICES_DIR", self.services_dir)
        self.p3 = mock.patch.object(registry_mod, "MEMORY_ENGINES_DIR", self.engines_dir)
        self.p1.start()
        self.p2.start()
        self.p3.start()
        self.addCleanup(self.p1.stop)
        self.addCleanup(self.p2.stop)
        self.addCleanup(self.p3.stop)

    def test_service_config_roundtrip_preserves_engine_and_permissions(self):
        self.config_file.write_text('[engine]\nroot = "/custom/engine"\n', encoding="utf-8")
        service_config.save_service("svc", {
            "endpoint": "https://memory.example.test", "auth": "bearer",
            "token": "secret", "account_id": "acct",
        })
        loaded = service_config.get_service("svc")
        self.assertEqual(loaded["token"], "secret")
        self.assertEqual(loaded["account_id"], "acct")
        self.assertIn('root = "/custom/engine"', self.config_file.read_text(encoding="utf-8"))
        if os.name != "nt":
            self.assertEqual(oct(self.config_file.stat().st_mode & 0o777), "0o600")
        self.assertTrue(service_config.remove_service("svc"))
        self.assertIsNone(service_config.get_service("svc"))

    def test_plugin_discovery_does_not_execute_and_loads_on_select(self):
        sentinel = self.tmp / "executed"
        (self.services_dir / "demo.py").write_text(
            "from pathlib import Path\n"
            f"Path({str(sentinel)!r}).write_text('ran')\n"
            "class E:\n"
            "    def __init__(self, config): self.config = config\n"
            "    def recall(self, query): return []\n"
            "def SERVICE(config): return E(config)\n",
            encoding="utf-8",
        )
        (self.services_dir / "demo.toml").write_text(
            'id = "demo"\nname = "Demo"\nversion = "1.0"\n', encoding="utf-8",
        )
        self.assertIn("demo", engine_ids())
        self.assertFalse(sentinel.exists())
        engine = get_engine("demo", self.tmp / "data")
        self.assertTrue(sentinel.exists())
        self.assertEqual(engine.config["id"], "demo")

    def test_plugin_sidecar_error_and_conflict(self):
        (self.services_dir / "bad.py").write_text("def SERVICE(config): raise RuntimeError\n", encoding="utf-8")
        (self.services_dir / "bad.toml").write_text('id = "other"\n', encoding="utf-8")
        with self.assertRaises(MemoryEngineError):
            get_engine("bad", self.tmp / "data")

        (self.services_dir / "dup.py").write_text(
            "class E:\n    def recall(self, query): return []\n"
            "def SERVICE(config): return E()\n", encoding="utf-8",
        )
        (self.engines_dir / "dup.py").write_text("ENGINE = lambda path: None\n", encoding="utf-8")
        with self.assertRaises(MemoryEngineError):
            get_engine("dup", self.tmp / "data")

    def test_registry_routes_service_record_to_third_party_client(self):
        service_config.save_service("svc", {"endpoint": "https://memory.example.test"})
        fake = object()
        with mock.patch.object(registry_mod, "ThirdPartyServiceClient", return_value=fake) as cls:
            self.assertIs(get_engine("svc", self.tmp / "data"), fake)
        cls.assert_called_once_with("svc", {"endpoint": "https://memory.example.test"})

    def test_entry_point_plugin_discovery_and_load(self):
        sentinel = self.tmp / "ep_executed"
        site = self.tmp / "site"
        site.mkdir()
        (site / "ep_plugin.py").write_text(
            "from pathlib import Path\n"
            f"Path({str(sentinel)!r}).write_text('ran')\n"
            "class E:\n"
            "    def __init__(self, config): self.config = config\n"
            "    def recall(self, query): return []\n"
            "def SERVICE(config): return E(config)\n",
            encoding="utf-8",
        )
        dist = site / "demo_service-1.0.dist-info"
        dist.mkdir()
        (dist / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: demo-service\nVersion: 1.0\n"
            "Summary: Demo service plugin\n",
            encoding="utf-8",
        )
        (dist / "entry_points.txt").write_text(
            "[aaa.memory_services]\nepdemo = ep_plugin:SERVICE\n", encoding="utf-8",
        )
        old_path = list(sys.path)
        sys.path.insert(0, str(site))
        importlib.invalidate_caches()
        self.addCleanup(sys.path.__setitem__, slice(None), old_path)
        self.addCleanup(lambda: sys.modules.pop("ep_plugin", None))
        self.assertIn("epdemo", engine_ids())
        discovered = {item["id"]: item for item in service_plugins.discover()}
        self.assertEqual(discovered["epdemo"]["source"], "entry_point")
        self.assertEqual(discovered["epdemo"].get("version"), "1.0")
        self.assertFalse(sentinel.exists())
        engine = get_engine("epdemo", self.tmp / "data")
        self.assertTrue(sentinel.exists())
        self.assertEqual(engine.config["id"], "epdemo")

    def test_service_record_and_memory_services_plugin_can_combine(self):
        (self.services_dir / "combo.py").write_text(
            "class E:\n"
            "    def __init__(self, config): self.config = config\n"
            "    def recall(self, query): return []\n"
            "def SERVICE(config): return E(config)\n",
            encoding="utf-8",
        )
        service_config.save_service("combo", {"endpoint": "https://memory.example.test"})
        engine = get_engine("combo", self.tmp / "data")
        self.assertEqual(engine.config["endpoint"], "https://memory.example.test")


class ServiceCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aaa-mem-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.config_file = self.tmp / "engine-client.toml"
        self.patch = mock.patch.object(paths, "ENGINE_CLIENT_FILE", self.config_file)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.state = SimpleNamespace(settings=Settings())

    def run_memory(self, text: str) -> str:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            memory_mod._memory_command(self.state, text)
        return buf.getvalue()

    def test_service_add_list_edit_remove_masks_token(self):
        out = self.run_memory(
            "service add svc https://memory.example.test --auth bearer --token topsecret --account acct",
        )
        self.assertIn("已保存第三方记忆服务", out)
        self.assertNotIn("topsecret", out)
        listed = self.run_memory("service list")
        self.assertIn("svc", listed)
        self.assertIn("token=已设置", listed)
        self.assertNotIn("topsecret", listed)
        edited = self.run_memory("service edit svc --token newsecret")
        self.assertIn("已更新第三方记忆服务", edited)
        self.assertNotIn("newsecret", edited)
        record = service_config.get_service("svc")
        self.assertEqual(record["token"], "newsecret")
        self.assertEqual(record["endpoint"], "https://memory.example.test")
        edited_keep = self.run_memory("service edit svc --endpoint https://new.example.test")
        self.assertIn("已更新第三方记忆服务", edited_keep)
        record = service_config.get_service("svc")
        self.assertEqual(record["token"], "newsecret")
        self.assertEqual(record["endpoint"], "https://new.example.test")
        removed = self.run_memory("service remove svc")
        self.assertIn("已移除服务记录", removed)
        self.assertIsNone(service_config.get_service("svc"))

    def test_service_test_and_validation(self):
        self.run_memory("service add svc https://memory.example.test")
        fake = SimpleNamespace(
            server={"name": "demo", "version": "1.2"},
            capabilities=frozenset({"recall", "health"}),
            closed=False,
        )
        fake.health = lambda: {"status": "ok"}
        fake.close = lambda: setattr(fake, "closed", True)
        with mock.patch.object(memory_mod, "ThirdPartyServiceClient", return_value=fake):
            out = self.run_memory("service test svc")
        self.assertIn("握手成功", out)
        self.assertIn("健康状态：ok", out)
        self.assertTrue(fake.closed)
        bad = self.run_memory("service add miniviking https://memory.example.test")
        self.assertIn("保留名", bad)
        bad_http = self.run_memory("service add remote http://example.test")
        self.assertIn("HTTPS", bad_http)


if __name__ == "__main__":
    unittest.main()
