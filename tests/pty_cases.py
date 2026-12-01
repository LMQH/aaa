"""PTY 驱动的交互面用例：HITL 审批与 /provide 向导。

独立文件，避免把 PTY 的噪声塞进 e2e.py；由 `e2e.py --pty` 导入调用。
"""

from __future__ import annotations

import json
import os
import pty
import select
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
PYTHON = os.environ.get("AAA_PYTHON", sys.executable)

# 向导交互的等待上限：探查模型需要一次网络请求。
PROMPT_TIMEOUT = 120.0


class PtyRepl:
    """把 REPL 放进伪终端，按文本等待与发送按键。"""

    def __init__(self, home: Path, work: Path, *, bootstrap: str | None = None) -> None:
        env = os.environ.copy()
        env.pop("ALL_PROXY", None)
        env.pop("all_proxy", None)
        env["HOME"] = str(home)
        env["PYTHONPATH"] = os.pathsep.join((str(SRC), str(ROOT / "tests")))
        self.master, slave = pty.openpty()
        self.proc = subprocess.Popen(
            [PYTHON, "-c", bootstrap] if bootstrap else [PYTHON, "-m", "aaa"],
            cwd=str(work),
            env=env,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            close_fds=True,
        )
        os.close(slave)
        self.buffer = ""

    def send(self, text: str) -> None:
        os.write(self.master, text.encode())

    def wait_for(self, pattern: str, timeout: float = PROMPT_TIMEOUT) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            remaining = max(0.0, deadline - time.time())
            ready, _, _ = select.select([self.master], [], [], remaining)
            if not ready:
                return False
            try:
                chunk = os.read(self.master, 4096).decode("utf-8", "replace")
            except OSError:
                return False
            if not chunk:
                break
            self.buffer += chunk
            if pattern in self.buffer:
                return True
        return False

    def close(self) -> str:
        try:
            self.send("/exit\r")
        except OSError:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        try:
            os.close(self.master)
        except OSError:
            pass
        return self.buffer


def background_delegation_case() -> None:
    """真实 CLI：子任务未完成时可继续输入，终态自动回流且重启后可查。"""
    import re

    with tempfile.TemporaryDirectory(prefix="aaa-bg-pty-") as directory:
        root = Path(directory)
        home, work = root / "home", root / "work"
        work.mkdir()
        (home / ".aaa").mkdir(parents=True)
        secret = home / ".aaa" / "secret.yaml"
        secret.write_text(json.dumps({
            "version": 2,
            "default": {"provider": "offline", "model": "fixture"},
            "providers": {"offline": {
                "api": "openai-completions", "base_url": "http://127.0.0.1:1/v1",
                "api_key": "offline", "models": [{"id": "fixture"}],
            }},
        }), encoding="utf-8")
        secret.chmod(0o600)
        bootstrap = """
import asyncio
from pathlib import Path
from aaa.cli.app import main
from aaa.model.catalog import Catalog
from fixtures import FakeModel, text, tool_call

class Model(FakeModel):
    def __init__(self):
        super().__init__([])
        self.step = 0

    def invoke(self, **kwargs):
        msg = [m.content for m in kwargs["messages"] if m.role == "user"][-1]
        if "start-background" in msg:
            self.step += 1
            if self.step == 1:
                return tool_call("register_delegation", {"definition": {
                    "entry": "worker", "definitions": {"worker": {"kind": "agent", "instructions": "work"}},
                }})
            if self.step == 2:
                return tool_call("delegate_task", {"tasks": [{"ref": "worker", "input": "held-child"}],
                                                   "background": True})
            return text("dispatch-returned")
        if "foreground-input" in msg:
            return text("foreground-complete")
        if "BG-FIXTURE-RESULT" in msg:
            return text("automatic-delivery-complete")
        raise AssertionError(msg)

    async def ainvoke(self, **kwargs):
        async with asyncio.timeout(6):
            while not Path("release").exists():
                await asyncio.sleep(.02)
        return text("BG-FIXTURE-RESULT")

Catalog.build = lambda *args: Model()
Catalog.title_model = lambda *args: FakeModel([text("async-delegation")])
"""
        repl = PtyRepl(home, work, bootstrap=bootstrap + "\nmain()\n")
        try:
            assert repl.wait_for("❯", 5), repl.buffer[-1200:]
            repl.buffer = ""
            repl.send("start-background\r")
            assert repl.wait_for("dispatch-returned", 5), repl.buffer[-1600:]
            repl.buffer = repl.buffer.partition("dispatch-returned")[2]
            assert repl.wait_for("Shift+Tab 切换权限", 5), repl.buffer[-1600:]
            repl.buffer = ""
            repl.send("foreground-input\r")
            assert repl.wait_for("foreground-complete", 5), repl.buffer[-1600:]
            repl.buffer = repl.buffer.partition("foreground-complete")[2]
            assert repl.wait_for("Shift+Tab 切换权限", 5), repl.buffer[-1600:]
            (work / "release").touch()
            assert repl.wait_for("automatic-delivery-complete", 5), repl.buffer[-1600:]
            match = re.search(r"后台任务 ([a-f0-9]+)/1 已完成", repl.buffer)
            assert match, repl.buffer[-1600:]
            batch = match[1]
        finally:
            repl.close()
        repl = PtyRepl(home, work, bootstrap=bootstrap + "\nmain(['-c'])\n")
        try:
            assert repl.wait_for("❯", 5), repl.buffer[-1200:]
            repl.send(f"/session results {batch}\r")
            assert repl.wait_for("BG-FIXTURE-RESULT", 5), repl.buffer[-1600:]
            assert "automatic-delivery-complete" not in repl.buffer, repl.buffer[-1600:]
        finally:
            repl.close()


def _home() -> Path:
    home = Path(tempfile.mkdtemp(prefix="aaa-pty-"))
    (home / ".aaa").mkdir(parents=True, exist_ok=True)
    return home


def hitl_case(record) -> None:
    """P2.11：离线驱动真实 CLI，核对只读子目录的写入审批：批准后落盘，拒绝即中止。"""
    name = "P2.11 HITL 真实确认（PTY）"
    home = _home()
    work = Path(tempfile.mkdtemp(prefix="aaa-ws-"))
    readonly = work / ".git"
    readonly.mkdir()
    inside = work / "inside"
    approved, refused = readonly / "approved.txt", readonly / "refused.txt"
    secret = home / ".aaa" / "secret.yaml"
    secret.write_text(json.dumps({
        "version": 2,
        "default": {"provider": "offline", "model": "fixture"},
        "providers": {"offline": {
            "api": "openai-completions", "base_url": "http://127.0.0.1:1/v1",
            "api_key": "offline", "models": [{"id": "fixture"}],
        }},
    }), encoding="utf-8")
    secret.chmod(0o600)
    (home / ".aaa" / "config.toml").write_text(
        '[boundary]\ndefault_mode = "workspace-write"\n', encoding="utf-8",
    )
    # 只替换模型回复；Agno 暂停、CLI 渲染、按键和工具执行均走正式路径。
    # 两轮共用一个脚本队列：无论每轮是否重建 Agent，回放顺序都一致。
    bootstrap = f"""
from aaa.cli.app import main
from aaa.model.catalog import Catalog
from fixtures import FakeModel, text, tool_call

class Scripted(FakeModel):
    queue = [
        tool_call("run_shell_command", {{"args": ["touch", {str(inside)!r}]}}),
        tool_call("write_file", {{"path": {str(approved)!r}, "content": "approved-content"}}),
        text("fixture-complete"),
        tool_call("write_file", {{"path": {str(refused)!r}, "content": "must-not-land"}}),
        text("fixture-complete"),
    ]

    def __init__(self):
        super().__init__([])
        self.script = self.queue

Catalog.build = lambda *args: Scripted()
Catalog.title_model = lambda *args: FakeModel([text("HITL")])
main()
"""
    repl = PtyRepl(home, work, bootstrap=bootstrap)
    try:
        if not repl.wait_for("❯", timeout=10):
            record(name, "FAIL", f"REPL 未就绪；尾部：{repl.buffer[-300:]!r}")
            return
        repl.buffer = ""  # 只看这一轮审批面板的输出
        repl.send("检查文件审批\r")
        if not repl.wait_for("审批待处理", timeout=10):
            record(name, "FAIL", f"未出现审批提示；尾部：{repl.buffer[-300:]!r}")
            return
        if "本会话总是允许" in repl.buffer:
            record(name, "FAIL", "需要拦截的动作不应提供「本会话总是允许」")
            return
        if not inside.exists() or approved.exists():
            record(name, "FAIL", "区内命令应已自动执行，只读子目录的写入应仍在等待批准")
            return
        time.sleep(0.55)  # 面板揭示后有 500 ms 防误触窗口。
        repl.send("\r")
        if not (repl.wait_for("fixture-complete", timeout=10) and approved.is_file()
                and approved.read_text(encoding="utf-8") == "approved-content"):
            record(name, "FAIL", f"批准后未写入只读子目录；尾部：{repl.buffer[-300:]!r}")
            return
        # 第二轮：同类写入被拒绝，本轮中止，文件不落盘。
        repl.buffer = ""
        if not repl.wait_for("Shift+Tab 切换权限", timeout=10):
            record(name, "FAIL", f"第一轮结束后未回到空闲；尾部：{repl.buffer[-300:]!r}")
            return
        repl.buffer = ""
        repl.send("再检查一次\r")
        if not repl.wait_for("审批待处理", timeout=10):
            record(name, "FAIL", f"第二轮未出现审批提示；尾部：{repl.buffer[-300:]!r}")
            return
        time.sleep(0.55)
        repl.send("\x1b")
        if repl.wait_for("已中止", timeout=10) and not refused.exists():
            record(name, "PASS", "区内命令自动执行；只读子目录的写入批准后落盘、拒绝即中止")
        else:
            record(name, "FAIL", f"拒绝后应中止且不落盘；尾部：{repl.buffer[-300:]!r}")
    finally:
        repl.close()


def wizard_case(record, api_key: str) -> None:
    """P2.12：首次启动的 /provide 向导走自定义路径并真实探查落盘。"""
    name = "P2.12 /provide 真实向导（PTY）"
    home = _home()
    secret = home / ".aaa" / "secret.yaml"
    repl = PtyRepl(home, Path(tempfile.mkdtemp(prefix="aaa-ws-")))
    try:
        if not repl.wait_for("首次启动"):
            record(name, "FAIL", f"未进入向导；尾部：{repl.buffer[-200:]}")
            return
        if not repl.wait_for("平台"):
            record(name, "FAIL", f"未询问平台；尾部：{repl.buffer[-200:]}")
            return
        sys.path.insert(0, str(SRC))
        from aaa.model.provider import PRESETS  # noqa: E402  e2e 单跑时由上一行补 src 路径

        repl.send("\x1b[B" * len(PRESETS) + "\r")  # 逐项下移到「自定义」
        if not repl.wait_for("渠道 id"):
            record(name, "FAIL", f"未询问渠道 id；尾部：{repl.buffer[-200:]}")
            return
        repl.send("dsofficial\r")
        if not repl.wait_for("协议"):
            record(name, "FAIL", f"未询问协议；尾部：{repl.buffer[-200:]}")
            return
        repl.send("\r")  # 默认 deepseek 原生
        if not repl.wait_for("Base URL"):
            record(name, "FAIL", f"未询问 Base URL；尾部：{repl.buffer[-200:]}")
            return
        repl.send("\r")  # 默认 https://api.deepseek.com
        if not repl.wait_for("API Key"):
            record(name, "FAIL", f"未询问 API Key；尾部：{repl.buffer[-200:]}")
            return
        repl.send(api_key + "\r")
        if not repl.wait_for("启用哪些模型", timeout=PROMPT_TIMEOUT):
            record(name, "FAIL", f"探查后未出现模型清单；尾部：{repl.buffer[-400:]}")
            return
        repl.send(" ")  # 勾选第一项
        time.sleep(0.3)
        repl.send("\r")
        if not repl.wait_for("上下文窗口"):
            record(name, "FAIL", f"未询问上下文窗口；尾部：{repl.buffer[-300:]}")
            return
        repl.send("\r")  # 接受探查到的默认值
        if not repl.wait_for("默认模型"):
            record(name, "FAIL", f"未询问默认模型；尾部：{repl.buffer[-300:]}")
            return
        repl.send("\r")
        if not repl.wait_for("已保存"):
            record(name, "FAIL", f"未落盘；尾部：{repl.buffer[-300:]}")
            return

        import yaml

        data = yaml.safe_load(secret.read_text(encoding="utf-8"))
        channel = data["providers"]["dsofficial"]
        mode = secret.stat().st_mode & 0o777
        if mode != 0o600:
            record(name, "FAIL", f"落盘权限 {oct(mode)}，期望 0o600")
            return
        record(
            name,
            "PASS",
            f"渠道 {channel['api']} · {len(channel['models'])} 个模型 · 默认 {data['default']}",
        )
    finally:
        repl.close()


def preset_case(record) -> None:
    """P2.13：预置路径一键建渠道——跳过协议与地址，探查失败回落手填。"""
    name = "P2.13 /provide 预置向导（PTY）"
    home = _home()
    secret = home / ".aaa" / "secret.yaml"
    repl = PtyRepl(home, Path(tempfile.mkdtemp(prefix="aaa-ws-")))
    try:
        if not repl.wait_for("首次启动"):
            record(name, "FAIL", f"未进入向导；尾部：{repl.buffer[-200:]}")
            return
        if not repl.wait_for("平台"):
            record(name, "FAIL", f"未询问平台；尾部：{repl.buffer[-200:]}")
            return
        sys.path.insert(0, str(SRC))
        from aaa.model.provider import PRESETS  # noqa: E402  e2e 单跑时由上一行补 src 路径

        kimi_at = next(i for i, preset in enumerate(PRESETS) if preset.id == "kimi")
        repl.send("\x1b[B" * kimi_at + "\r")  # 下移到 Kimi
        if not repl.wait_for("渠道 id"):
            record(name, "FAIL", f"未询问渠道 id；尾部：{repl.buffer[-200:]}")
            return
        repl.send("\r")  # 接受预填 kimi
        if not repl.wait_for("API Key"):
            record(name, "FAIL", f"未跳到 API Key（协议/地址应跳过）；尾部：{repl.buffer[-200:]}")
            return
        repl.send("sk-preset-fake\r")
        if not repl.wait_for("手动输入", timeout=PROMPT_TIMEOUT):
            record(name, "FAIL", f"探查失败后未回落手填；尾部：{repl.buffer[-400:]}")
            return
        repl.send("moonshot-v1-8k\r")
        if not repl.wait_for("上下文窗口"):
            record(name, "FAIL", f"未询问上下文窗口；尾部：{repl.buffer[-300:]}")
            return
        repl.send("\r")  # 接受默认值（settings 默认 1_000_000）
        if not repl.wait_for("默认模型"):
            record(name, "FAIL", f"未询问默认模型；尾部：{repl.buffer[-300:]}")
            return
        repl.send("\r")
        if not repl.wait_for("已保存"):
            record(name, "FAIL", f"未落盘；尾部：{repl.buffer[-300:]}")
            return

        import yaml

        data = yaml.safe_load(secret.read_text(encoding="utf-8"))
        channel = data["providers"]["kimi"]
        mode = secret.stat().st_mode & 0o777
        if mode != 0o600:
            record(name, "FAIL", f"落盘权限 {oct(mode)}，期望 0o600")
            return
        if (
            channel["api"] != "moonshot"
            or channel["base_url"] != "https://api.moonshot.cn/v1"
            or channel["name"] != "Kimi"
            or channel["models"][0]["id"] != "moonshot-v1-8k"
            or channel["models"][0]["context_window"] != 1_000_000
        ):
            record(name, "FAIL", f"落盘字段不符预置：{channel}")
            return
        if data["default"] != {"provider": "kimi", "model": "moonshot-v1-8k"}:
            record(name, "FAIL", f"默认模型不符：{data['default']}")
            return
        record(name, "PASS", f"预置渠道 {channel['name']} · api={channel['api']} · 权限 0600")
    finally:
        repl.close()
