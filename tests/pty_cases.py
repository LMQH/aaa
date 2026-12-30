"""PTY 驱动的交互面用例：HITL 审批与 /provide 向导。

独立文件，避免把 PTY 的噪声塞进 e2e.py；由 `e2e.py --pty` 导入调用。
"""

from __future__ import annotations

import atexit
import json
import os
import pty
import re
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
PYTHON = os.environ.get("AAA_PYTHON", sys.executable)

# 向导交互的等待上限：探查模型需要一次网络请求。
PROMPT_TIMEOUT = 120.0

_TEMP_DIRS: list[Path] = []


def _tempdir(prefix: str) -> Path:
    """本次运行创建的临时目录统一登记，退出时清理，避免堆积在系统临时目录。"""
    path = Path(tempfile.mkdtemp(prefix=prefix))
    _TEMP_DIRS.append(path)
    return path


atexit.register(lambda: [shutil.rmtree(path, ignore_errors=True) for path in _TEMP_DIRS])


def _own_terminal() -> None:
    """子进程侧：把已经接到标准输入上的伪终端设为自己的控制终端。"""
    import fcntl
    import termios

    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


class PtyRepl:
    """把 REPL 放进伪终端，按文本等待与发送按键。"""

    def __init__(self, home: Path, work: Path, *, bootstrap: str | None = None,
                 controlling: bool = False, extra_env: dict[str, str] | None = None) -> None:
        env = os.environ.copy()
        env.pop("ALL_PROXY", None)
        env.pop("all_proxy", None)
        # 隔离靠 HOME 生效：这两个变量一旦外泄，子进程会改用真实的 Agent 家目录。
        env.pop("AAA_BASE_HOME", None)
        env.pop("AAA_AGENT", None)
        env["HOME"] = str(home)
        env["PYTHONPATH"] = os.pathsep.join((str(SRC), str(ROOT / "tests")))
        if extra_env:
            env.update(extra_env)
        self.master, slave = pty.openpty()
        options = {}
        if controlling:
            # 让伪终端成为子进程的控制终端：按键产生的信号才会发给子进程，与真实终端一致。
            options = {"start_new_session": True, "preexec_fn": _own_terminal}
        self.proc = subprocess.Popen(
            [PYTHON, "-c", bootstrap] if bootstrap else [PYTHON, "-m", "aaa"],
            cwd=str(work),
            env=env,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            close_fds=True,
            **options,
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
        agent_dir(home).mkdir(parents=True)
        secret = agent_dir(home) / "secret.yaml"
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
                return tool_call("delegate_task", {"tasks": [{"ref": "worker", "input": "held-child"}]})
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

Catalog.build = lambda *args, **kwargs: Model()
Catalog.title_model = lambda *args: FakeModel([text("async-delegation")])
"""
        repl = PtyRepl(home, work, bootstrap=bootstrap + "\nmain()\n")
        try:
            assert repl.wait_for("❯", 5), repl.buffer[-1200:]
            repl.buffer = ""
            repl.send("start-background\r")
            assert repl.wait_for("dispatch-returned", 5), repl.buffer[-1600:]
            repl.buffer = repl.buffer.partition("dispatch-returned")[2]
            assert repl.wait_for("输入 / 查看常用操作", 5), repl.buffer[-1600:]
            repl.buffer = ""
            repl.send("foreground-input\r")
            assert repl.wait_for("foreground-complete", 5), repl.buffer[-1600:]
            repl.buffer = repl.buffer.partition("foreground-complete")[2]
            assert repl.wait_for("输入 / 查看常用操作", 5), repl.buffer[-1600:]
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


AGENT_HOME = Path(".aaa") / "agent" / "agents" / "amaterasu"


def agent_dir(home: Path) -> Path:
    """临时 HOME 里 Main Agent 的家目录（实例布局：`agent/agents/<标识>/`）。"""
    return home / AGENT_HOME


def _home() -> Path:
    home = _tempdir("aaa-pty-")
    agent_dir(home).mkdir(parents=True, exist_ok=True)
    return home


def hitl_case(record) -> None:
    """P2.11：离线驱动真实 CLI，核对只读子目录的写入审批：批准后落盘，拒绝只废该次调用。"""
    name = "P2.11 HITL 真实确认（PTY）"
    home = _home()
    work = _tempdir("aaa-ws-")
    readonly = work / ".git"
    readonly.mkdir()
    inside = work / "inside"
    approved, refused = readonly / "approved.txt", readonly / "refused.txt"
    secret = agent_dir(home) / "secret.yaml"
    secret.write_text(json.dumps({
        "version": 2,
        "default": {"provider": "offline", "model": "fixture"},
        "providers": {"offline": {
            "api": "openai-completions", "base_url": "http://127.0.0.1:1/v1",
            "api_key": "offline", "models": [{"id": "fixture"}],
        }},
    }), encoding="utf-8")
    secret.chmod(0o600)
    (agent_dir(home) / "config.toml").write_text(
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

Catalog.build = lambda *args, **kwargs: Scripted()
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
        # 待批详情必须是当前 write_file，而非先前完成的 shell。
        repl.buffer = ""
        repl.send("\x0f")
        if not repl.wait_for("Esc 关闭", timeout=10):
            record(name, "FAIL", f"审批详情未展开；尾部：{repl.buffer[-500:]!r}")
            return
        if "write_file" not in repl.buffer:
            record(name, "FAIL", f"审批详情未显示待批工具；尾部：{repl.buffer[-500:]!r}")
            return
        repl.send("\x0f")
        time.sleep(0.55)  # 面板揭示后有 500 ms 防误触窗口。
        repl.send("\r")
        if not (repl.wait_for("fixture-complete", timeout=10) and approved.is_file()
                and approved.read_text(encoding="utf-8") == "approved-content"):
            record(name, "FAIL", f"批准后未写入只读子目录；尾部：{repl.buffer[-300:]!r}")
            return
        # 第二轮：同类写入被拒绝，本轮中止，文件不落盘。
        repl.buffer = ""
        if not repl.wait_for("输入 / 查看常用操作", timeout=10):
            record(name, "FAIL", f"第一轮结束后未回到空闲；尾部：{repl.buffer[-300:]!r}")
            return
        repl.buffer = ""
        repl.send("再检查一次\r")
        if not repl.wait_for("审批待处理", timeout=10):
            record(name, "FAIL", f"第二轮未出现审批提示；尾部：{repl.buffer[-300:]!r}")
            return
        time.sleep(0.55)
        repl.send("\x1b")
        if repl.wait_for("已拒绝", timeout=10) and not refused.exists():
            record(name, "PASS", "区内命令自动执行；只读子目录的写入批准后落盘、拒绝只废该次调用")
        else:
            record(name, "FAIL", f"拒绝后应继续且不落盘；尾部：{repl.buffer[-300:]!r}")
    finally:
        repl.close()


def wizard_case(record, api_key: str) -> None:
    """P2.12：首次启动的 /provide 向导走自定义路径并真实探查落盘。"""
    name = "P2.12 /provide 真实向导（PTY）"
    home = _home()
    secret = agent_dir(home) / "secret.yaml"
    repl = PtyRepl(home, _tempdir("aaa-ws-"))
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
    secret = agent_dir(home) / "secret.yaml"
    repl = PtyRepl(home, _tempdir("aaa-ws-"))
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


def visual_case(record) -> None:
    """P2.14：视觉与运行态——顶细线/状态条渲染、主题与动效热切、Esc 只打断且保留草稿。"""
    name = "P2.14 视觉与运行态（PTY）"
    home = _home()
    work = _tempdir("aaa-ws-")
    secret = agent_dir(home) / "secret.yaml"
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
from fixtures import FakeModel, text

class Model(FakeModel):
    def __init__(self):
        super().__init__([])
        self.count = 0

    def invoke(self, **kwargs):
        msg = [m.content for m in kwargs["messages"] if m.role == "user"][-1]
        if "draft-pending" in msg and not Path("release").exists():
            raise AssertionError("Esc 不应把草稿发送给模型")
        if "slow" in msg:
            import time
            deadline = time.time() + 10
            while not Path("release").exists() and time.time() < deadline:
                time.sleep(.02)
        self.count += 1
        return text(f"reply-{self.count}")

    async def ainvoke(self, **kwargs):
        msg = [m.content for m in kwargs["messages"] if m.role == "user"][-1]
        if "draft-pending" in msg and not Path("release").exists():
            raise AssertionError("Esc 不应把草稿发送给模型")
        if "slow" in msg:
            async with asyncio.timeout(10):
                while not Path("release").exists():
                    await asyncio.sleep(.02)
        self.count += 1
        return text(f"reply-{self.count}")

Catalog.build = lambda *args, **kwargs: Model()
Catalog.title_model = lambda *args: FakeModel([text("visual")])
"""
    repl = PtyRepl(home, work, bootstrap=bootstrap + "\nmain()\n")
    try:
        if not repl.wait_for("❯", 10):
            record(name, "FAIL", f"REPL 未就绪；尾部：{repl.buffer[-300:]!r}")
            return
        # 操作台：全宽顶细线与状态条（模型段）同时在场。
        if "──" not in repl.buffer or "fixture" not in repl.buffer:
            record(name, "FAIL", f"操作台未渲染顶细线或状态条；尾部：{repl.buffer[-300:]!r}")
            return
        # ui.theme / ui.motion 即时切换：改完回到空闲提示，无需重启。
        for theme in ("ansi", "contrast", "light"):
            repl.buffer = ""
            repl.send(f"/config ui.theme {theme}\r")
            if not repl.wait_for(f"ui.theme = {theme}", 10):
                record(name, "FAIL", f"{theme} 主题切换失败；尾部：{repl.buffer[-500:]!r}")
                return
        repl.buffer = ""
        repl.send("/config ui.motion none\r")
        if not repl.wait_for("输入 / 查看常用操作", 10):
            record(name, "FAIL", f"动效切换后未回到空闲；尾部：{repl.buffer[-300:]!r}")
            return
        # 运行中 Esc：草稿原样保留、绝不自动发送；打断完成后草稿可按 Enter 正常发送。
        repl.buffer = ""
        repl.send("slow\r")
        if not repl.wait_for("正在理解", 10):
            record(name, "FAIL", f"运行态未显示当前阶段；尾部：{repl.buffer[-300:]!r}")
            return
        repl.send("draft-pending")
        time.sleep(0.3)
        repl.send("\x1b")
        if not repl.wait_for("已请求停止", 10):
            record(name, "FAIL", f"Esc 未立即打断；尾部：{repl.buffer[-300:]!r}")
            return
        (work / "release").touch()
        # 被取消轮次的内容不进入上下文，收尾是取消提示而非模型输出。
        if not repl.wait_for("已取消", 15):
            record(name, "FAIL", f"打断后未以取消收尾；尾部：{repl.buffer[-400:]!r}")
            return
        # 等运行彻底收尾（handle 清空后的空闲提示），再按 Enter 提交草稿。
        if not repl.wait_for("输入 / 查看常用操作", 15):
            record(name, "FAIL", f"打断后未回到空闲；尾部：{repl.buffer[-400:]!r}")
            return
        time.sleep(0.5)
        repl.buffer = ""
        repl.send("\r")
        # 草稿按 Enter 作为新消息发出；Esc 从未自动发送过它。
        if not repl.wait_for("reply-2", 30):
            record(name, "FAIL", f"草稿按 Enter 未作为新消息发送；尾部：{repl.buffer[-4000:]!r}")
            return
        record(name, "PASS", "顶细线与状态条渲染；主题/动效热切；Esc 只打断且草稿保留后可发送")
    finally:
        repl.close()


def collaboration_case(record) -> None:
    """P2.15：工作模式——Shift+Tab/`/plan` 切换、plan 闭环四选一、`$grilling` 显式调用。

    核验：切换不改权限档、普通文本自然收尾、`<proposed_plan>` 触发四选一面板、
    「继续规划 / 执行当前会话 / 清空上下文并执行 / 退出不执行」各分支、`$` 补全与展开。
    """
    name = "P2.15 工作模式与 plan 闭环（PTY）"
    home = _home()
    modes_dir = agent_dir(home) / "modes"
    modes_dir.mkdir(parents=True, exist_ok=True)
    (modes_dir / "ask.md").write_text(
        "---\nname: 答疑\ndescription: 只答疑不改代码\nbadge: ASK\norder: 20\n---\n只答疑不改代码",
        encoding="utf-8",
    )
    work = _tempdir("aaa-collab-")
    secret = agent_dir(home) / "secret.yaml"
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
from aaa.cli.app import main
from aaa.model.catalog import Catalog
from fixtures import FakeModel, text

PLAN = "<proposed_plan>\\n# 测试计划\\n第一步：读代码\\n第二步：改\\n</proposed_plan>"

class Model(FakeModel):
    def __init__(self):
        super().__init__([])
        self.count = 0

    def _reply(self, kwargs):
        msg = [m.content for m in kwargs["messages"] if m.role == "user"][-1]
        self.count += 1
        if '<skill name="grilling">' in msg:
            return text("skill-ok")
        if "请按上述计划开始实施" in msg:
            return text("exec-current")
        if "测试计划" in msg and "第一步" in msg:
            return text("exec-fresh")
        if "计划" in msg:
            return text(PLAN)
        return text(f"reply-{self.count}")

    def invoke(self, **kwargs):
        return self._reply(kwargs)

    async def ainvoke(self, **kwargs):
        return self._reply(kwargs)

Catalog.build = lambda *args, **kwargs: Model()
# 标题生成改为本地桩：离线端点会让 openai 客户端重试约 10 秒，期间控制器仍忙，
# 下一条消息会被当成温和插话，面板轮就被吞掉。
import aaa.sessions.query as _session_query
_session_query.generate_title = lambda *args, **kwargs: "COLLAB"
"""
    repl = PtyRepl(home, work, bootstrap=bootstrap + "\nmain()\n")

    def wait_idle(timeout: float = 20.0) -> bool:
        """等控制器空闲（运行与标题生成结束后），再继续下一步输入。"""
        return repl.wait_for("输入 / 查看常用操作", timeout)

    try:
        if not wait_idle(10):
            record(name, "FAIL", f"REPL 未就绪；尾部：{repl.buffer[-300:]!r}")
            return
        # Shift+Tab：default → plan；角标出现且权限档不变（无 Mode 变更输出）。
        repl.buffer = ""
        repl.send("\x1b[Z")
        if not repl.wait_for("工作模式：plan", 10):
            record(name, "FAIL", f"Shift+Tab 未切入 plan；尾部：{repl.buffer[-500:]!r}")
            return
        if not repl.wait_for("▸ PLAN", 5):
            record(name, "FAIL", f"plan 角标未显示；尾部：{repl.buffer[-500:]!r}")
            return
        # 普通文本自然收尾（无结算守卫）。
        repl.buffer = ""
        repl.send("普通讨论\r")
        if not repl.wait_for("reply-1", 15):
            record(name, "FAIL", f"plan 模式普通文本未正常收尾；尾部：{repl.buffer[-500:]!r}")
            return
        if not wait_idle(20):
            record(name, "FAIL", f"第一轮结束后未回到空闲；尾部：{repl.buffer[-500:]!r}")
            return
        # `<proposed_plan>` → 四选一面板；先按 Esc（第 3 项）留在 Plan。
        repl.buffer = ""
        repl.send("给我计划\r")
        if not repl.wait_for("计划 · 测试计划", 15):
            record(name, "FAIL", f"计划卡片未渲染；尾部：{repl.buffer[-800:]!r}")
            return
        if "执行当前会话" not in repl.buffer or "清空上下文并执行" not in repl.buffer:
            record(name, "FAIL", f"四选一面板选项缺失；尾部：{repl.buffer[-800:]!r}")
            return
        time.sleep(0.6)
        repl.send("\x1b")
        time.sleep(0.5)
        # 面板已关：继续对话可达模型且仍在 plan（角标仍在）。
        repl.buffer = ""
        repl.send("继续讨论\r")
        if not repl.wait_for("reply-3", 15):
            record(name, "FAIL", f"留在 plan 后继续对话失败；尾部：{repl.buffer[-600:]!r}")
            return
        if "▸ PLAN" not in repl.buffer:
            record(name, "FAIL", f"Esc 后未停留在 plan；尾部：{repl.buffer[-600:]!r}")
            return
        if not wait_idle(20):
            record(name, "FAIL", f"继续讨论后未回到空闲；尾部：{repl.buffer[-600:]!r}")
            return
        # 第 1 项（默认高亮）：执行当前会话——切回 default 并发执行指令。
        repl.buffer = ""
        repl.send("给我计划\r")
        if not repl.wait_for("执行当前会话", 15):
            record(name, "FAIL", f"计划面板未再次出现；尾部：{repl.buffer[-600:]!r}")
            return
        time.sleep(0.6)
        repl.send("\r")
        if not repl.wait_for("已切回 default", 10):
            record(name, "FAIL", f"执行当前会话未切回 default；尾部：{repl.buffer[-600:]!r}")
            return
        if not repl.wait_for("exec-current", 15):
            record(name, "FAIL", f"执行指令未发送；尾部：{repl.buffer[-600:]!r}")
            return
        if not wait_idle(20):
            record(name, "FAIL", f"执行轮结束后未回到空闲；尾部：{repl.buffer[-600:]!r}")
            return
        # /plan 再入；第 2 项：清空上下文并执行——新会话仅带计划正文。
        repl.buffer = ""
        repl.send("/plan\r")
        if not repl.wait_for("工作模式：plan", 10):
            record(name, "FAIL", f"/plan 未切入；尾部：{repl.buffer[-400:]!r}")
            return
        repl.buffer = ""
        repl.send("给我计划\r")
        if not repl.wait_for("执行当前会话", 15):
            record(name, "FAIL", f"计划面板未出现；尾部：{repl.buffer[-600:]!r}")
            return
        repl.send("\x1b[B")
        time.sleep(0.6)
        repl.send("\r")
        if not repl.wait_for("仅携带计划正文", 10):
            record(name, "FAIL", f"清空上下文并执行未新建会话；尾部：{repl.buffer[-600:]!r}")
            return
        if not repl.wait_for("exec-fresh", 15):
            record(name, "FAIL", f"新会话未收到计划正文；尾部：{repl.buffer[-600:]!r}")
            return
        if not wait_idle(20):
            record(name, "FAIL", f"新会话执行轮结束后未回到空闲；尾部：{repl.buffer[-600:]!r}")
            return
        # 第 4 项：退出 Plan 模式但不执行。
        repl.buffer = ""
        repl.send("/plan\r")
        if not repl.wait_for("工作模式：plan", 10):
            record(name, "FAIL", f"/plan 未再切入；尾部：{repl.buffer[-400:]!r}")
            return
        repl.buffer = ""
        repl.send("给我计划\r")
        if not repl.wait_for("执行当前会话", 15):
            record(name, "FAIL", f"计划面板未出现；尾部：{repl.buffer[-600:]!r}")
            return
        for _ in range(3):
            repl.send("\x1b[B")
            time.sleep(0.2)
        time.sleep(0.5)
        repl.send("\r")
        if not repl.wait_for("已退出 Plan 模式", 10):
            record(name, "FAIL", f"退出不执行未生效；尾部：{repl.buffer[-600:]!r}")
            return
        if not wait_idle(20):
            record(name, "FAIL", f"退出后未回到空闲；尾部：{repl.buffer[-600:]!r}")
            return
        # `$grilling`：先看补全菜单，清空草稿后整句发送验证展开。
        repl.buffer = ""
        repl.send("$gr")
        if not repl.wait_for("Grill the user", 5):
            record(name, "FAIL", f"$ 补全未列出 grilling；尾部：{repl.buffer[-600:]!r}")
            return
        repl.send("\x03")  # 清空草稿，避免残留 `$gr` 拼成不存在的技能名。
        time.sleep(0.3)
        repl.buffer = ""
        repl.send("$grilling 这是什么\r")
        if not repl.wait_for("skill-ok", 15):
            record(name, "FAIL", f"$grilling 正文未展开；尾部：{repl.buffer[-800:]!r}")
            return
        record(name, "PASS", "Shift+Tab//plan 切换与角标；plan 普通收尾；四选一四条路径；$ 补全与展开")
    finally:
        repl.close()


def goal_case(record) -> None:
    """P2.16：澄清、批准、阻塞解除、自动续跑、真实工具证据验收与面板解除。"""
    name = "P2.16 目标模式闭环（PTY）"
    home = _home()
    work = _tempdir("aaa-goal-")
    (work / "answer.txt").write_text("PASS-MARK\n", encoding="utf-8")
    secret = agent_dir(home) / "secret.yaml"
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
from aaa.cli.app import main
from aaa.model.catalog import Catalog
from fixtures import FakeModel, text, tool_call

CONTRACT = '''<goal_contract>
<outcome>核对文件内容</outcome>
<deliverables>读取 answer.txt 并提供文件内容</deliverables>
<constraints>不修改公开接口</constraints>
<boundaries>仅限 answer.txt</boundaries>
<stop_conditions>需要改数据库时停下询问</stop_conditions>
</goal_contract>'''

class Model(FakeModel):
    def __init__(self):
        super().__init__([])
        self.count = 0

    def _reply(self, kwargs):
        msgs = [str(m.content) for m in kwargs["messages"] if m.role == "user"]
        msg = msgs[-1] if msgs else ""
        system = "".join(str(m.content) for m in kwargs["messages"] if m.role == "system")
        self.count += 1
        if "进入目标澄清阶段" in msg:
            return text(CONTRACT)
        if "目标已设定" in msg:
            return text("NEED-USER" if "<active_goal>" in system else "missing-goal-prompt")
        if "确认继续" in msg:
            return text("STILL-WORKING")
        if "自动续跑" in msg:
            if kwargs["messages"][-1].role == "tool":
                return text("已读取文件，核对完成")
            return tool_call("read_file", {"path": "answer.txt"})
        if "讨论一下" in msg:
            return text("DISCUSS")
        if msg.strip() == "after-clear":
            return text("goal-present" if "<active_goal>" in system else "goal-gone")
        return text(f"reply-{self.count}")

    def invoke(self, **kwargs):
        return self._reply(kwargs)

    async def ainvoke(self, **kwargs):
        return self._reply(kwargs)

Catalog.build = lambda *args, **kwargs: Model()
import aaa.cli.goal as _goal_mod
def _judge(state, goal, transcript):
    if "PASS-MARK" in transcript:
        return _goal_mod.JudgeResult("met", "验收输出已出现", (_goal_mod.Check(1, 1, "PASS-MARK"),))
    if "STILL-WORKING" in transcript:
        return _goal_mod.JudgeResult("continue", "继续执行")
    if "NEED-USER" in transcript:
        return _goal_mod.JudgeResult("needs_user", "请确认是否继续")
    return _goal_mod.JudgeResult("continue", "还没完成")
_goal_mod.judge_goal = _judge
_goal_mod.judge_blocker_clearance = lambda state, goal, user_text, summary: "确认继续" in user_text
import aaa.sessions.query as _session_query
_session_query.generate_title = lambda *args, **kwargs: "GOAL"
"""
    repl = PtyRepl(home, work, bootstrap=bootstrap + "\nmain()\n")

    def wait_idle(timeout: float = 20.0) -> bool:
        """等控制器空闲后再继续下一步输入。"""
        return repl.wait_for("输入 / 查看常用操作", timeout)

    def wait_buffer(*patterns: str, timeout: float = 10.0) -> bool:
        """先看已累积的缓冲区，再等新输出：用于同一屏里同时出现多个文案的判断。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if all(pattern in repl.buffer for pattern in patterns):
                return True
            ready, _, _ = select.select([repl.master], [], [], max(0.0, deadline - time.time()))
            if not ready:
                break
            try:
                chunk = os.read(repl.master, 4096).decode("utf-8", "replace")
            except OSError:
                break
            if not chunk:
                break
            repl.buffer += chunk
        return all(pattern in repl.buffer for pattern in patterns)

    try:
        if not wait_idle(10):
            record(name, "FAIL", f"REPL 未就绪；尾部：{repl.buffer[-300:]!r}")
            return
        repl.buffer = ""
        repl.send("/goal\r")
        if not repl.wait_for("当前没有目标", 10):
            record(name, "FAIL", f"/goal 无目标时未提示用法；尾部：{repl.buffer[-400:]!r}")
            return
        # 设定初始目标进入只读澄清：模型产出五项契约，面板显式批准后才开始执行。
        repl.buffer = ""
        repl.send("/goal 核对文件内容\r")
        if not repl.wait_for("契约草案已生成", 20):
            record(name, "FAIL", f"/goal 未进入澄清并解析契约；尾部：{repl.buffer[-900:]!r}")
            return
        if not wait_buffer("目标与完成条件：核对文件内容", "交付物与验收证据", timeout=10):
            record(name, "FAIL", f"契约卡片未显示五项条目；尾部：{repl.buffer[-900:]!r}")
            return
        if not wait_idle(20):
            record(name, "FAIL", f"澄清轮未回到空闲；尾部：{repl.buffer[-600:]!r}")
            return
        repl.buffer = ""
        repl.send("/goal\r")
        if not wait_buffer("批准并开始", "继续修改", "取消", timeout=10):
            record(name, "FAIL", f"契约批准面板未出现；尾部：{repl.buffer[-800:]!r}")
            return
        time.sleep(0.5)
        repl.send("\r")
        if not repl.wait_for("目标契约已批准", 10):
            record(name, "FAIL", f"批准契约后未开始目标首轮；尾部：{repl.buffer[-600:]!r}")
            return
        if not repl.wait_for("目标已暂停，需要你的输入：请确认是否继续", 20):
            record(name, "FAIL", f"needs_user 未暂停目标；尾部：{repl.buffer[-800:]!r}")
            return
        if not wait_idle(20):
            record(name, "FAIL", f"目标暂停后未回到空闲；尾部：{repl.buffer[-600:]!r}")
            return
        if "自动续跑" in repl.buffer:
            record(name, "FAIL", f"needs_user 后不应自动续跑；尾部：{repl.buffer[-600:]!r}")
            return
        if not repl.wait_for("GOAL 暂停", 5):
            record(name, "FAIL", f"暂停目标后角标未显示 GOAL 暂停；尾部：{repl.buffer[-800:]!r}")
            return
        # /goal 状态面板：显示状态与「继续目标 / 解除目标」，Esc 返回。
        repl.buffer = ""
        repl.send("/goal\r")
        if not wait_buffer("继续目标", "解除目标", timeout=10):
            record(name, "FAIL", f"/goal 状态面板未出现；尾部：{repl.buffer[-800:]!r}")
            return
        time.sleep(0.5)
        repl.send("\x1b")
        if not wait_idle(20):
            record(name, "FAIL", f"/goal 面板 Esc 后未回到空闲；尾部：{repl.buffer[-600:]!r}")
            return
        # 普通讨论回复不能让 judge 判定阻塞已解除。
        repl.buffer = ""
        repl.send("讨论一下\r")
        if not repl.wait_for("DISCUSS", 15):
            record(name, "FAIL", f"讨论回复未收到模型输出；尾部：{repl.buffer[-600:]!r}")
            return
        if not wait_idle(20):
            record(name, "FAIL", f"讨论回复未回到空闲；尾部：{repl.buffer[-600:]!r}")
            return
        if "已按你的回复继续目标" in repl.buffer or "自动续跑" in repl.buffer:
            record(name, "FAIL", f"未解除阻塞的回复不应恢复目标；尾部：{repl.buffer[-800:]!r}")
            return
        # 用户确认解除阻塞 → 自动恢复 → 首轮判定 continue → 自动续跑 → met。
        repl.buffer = ""
        repl.send("确认继续\r")
        if not repl.wait_for("已按你的回复继续目标", 10):
            record(name, "FAIL", f"用户回复后未自动恢复目标；尾部：{repl.buffer[-600:]!r}")
            return
        if not repl.wait_for("自动续跑", 20):
            record(name, "FAIL", f"判定 continue 后未自动续跑；尾部：{repl.buffer[-800:]!r}")
            return
        if not repl.wait_for("目标达成：验收输出已出现", 20):
            record(name, "FAIL", f"判定 met 后未报告目标达成；尾部：{repl.buffer[-800:]!r}")
            return
        if not wait_buffer("验收报告：", "PASS-MARK", "耗时", timeout=10):
            record(name, "FAIL", f"目标达成后未输出验收报告；尾部：{repl.buffer[-800:]!r}")
            return
        if not wait_idle(20):
            record(name, "FAIL", f"目标达成后未回到空闲；尾部：{repl.buffer[-600:]!r}")
            return
        # 已完成目标：/goal 面板只剩解除目标，默认首项 Enter 解除。
        repl.buffer = ""
        repl.send("/goal\r")
        if not wait_buffer("状态：已完成", "解除目标", timeout=10):
            record(name, "FAIL", f"已完成目标的 /goal 面板异常；尾部：{repl.buffer[-800:]!r}")
            return
        time.sleep(0.5)
        repl.send("\r")
        if not repl.wait_for("目标已解除", 10):
            record(name, "FAIL", f"面板选择解除后未清除目标；尾部：{repl.buffer[-600:]!r}")
            return
        if not wait_idle(20):
            record(name, "FAIL", f"解除目标后未回到空闲；尾部：{repl.buffer[-600:]!r}")
            return
        repl.buffer = ""
        repl.send("after-clear\r")
        if not repl.wait_for("goal-gone", 20):
            record(name, "FAIL", f"解除目标后系统提示词仍带目标；尾部：{repl.buffer[-600:]!r}")
            return
        if not wait_idle(20):
            record(name, "FAIL", f"解除后的对话未回到空闲；尾部：{repl.buffer[-600:]!r}")
            return
        record(name, "PASS", "设定目标注入；needs_user 暂停与角标；用户回复恢复；continue 自动续跑；met 停止；/goal 面板解除且提示词撤掉目标")
    finally:
        repl.close()
def work_mode_case(record) -> None:
    """P2.18：自定义声明式工作模式运行时与 /work 面板（PTY）。"""
    name = "P2.18 自定义工作模式运行时与 /work（PTY）"
    home = _home()
    work = _tempdir("aaa-workmode-")
    modes = agent_dir(home) / "modes"
    modes.mkdir(parents=True, exist_ok=True)
    (modes / "triage.md").write_text(
        "---\n"
        "name: 排查\n"
        "badge: TRI\n"
        "order: 30\n"
        "continuation_prompt: 继续排查\n"
        "require_contract: true\n"
        "max_turns: 2\n"
        "completion_marker: DONE-MARK\n"
        "---\n"
        "你在排查模式下工作。\n",
        encoding="utf-8",
    )
    secret = agent_dir(home) / "secret.yaml"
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
from aaa.cli.app import main
from aaa.model.catalog import Catalog
from fixtures import FakeModel, text

class Model(FakeModel):
    def __init__(self):
        super().__init__([])

    def _reply(self, kwargs):
        msgs = [str(m.content) for m in kwargs["messages"] if m.role == "user"]
        msg = msgs[-1] if msgs else ""
        if "开始排查" in msg:
            return text("FIRST-PASS")
        if "继续排查" in msg:
            replies = [str(m.content) for m in kwargs["messages"] if m.role == "assistant"]
            return text("DONE-MARK" if "SECOND-PASS" in replies else "SECOND-PASS")
        return text("unexpected-message")

    def invoke(self, **kwargs):
        return self._reply(kwargs)

    async def ainvoke(self, **kwargs):
        return self._reply(kwargs)

Catalog.build = lambda *args, **kwargs: Model()
import aaa.sessions.query as _session_query
_session_query.generate_title = lambda *args, **kwargs: "TRIAGE"
"""
    repl = PtyRepl(home, work, bootstrap=bootstrap + "\nmain()\n")

    def wait_buffer(*patterns: str, timeout: float = 10.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if all(pattern in repl.buffer for pattern in patterns):
                return True
            ready, _, _ = select.select([repl.master], [], [], max(0.0, deadline - time.time()))
            if not ready:
                break
            try:
                chunk = os.read(repl.master, 4096).decode("utf-8", "replace")
            except OSError:
                break
            if not chunk:
                break
            repl.buffer += chunk
        return all(pattern in repl.buffer for pattern in patterns)

    try:
        if not repl.wait_for("输入 / 查看常用操作", 20):
            record(name, "FAIL", f"REPL 未就绪；尾部：{repl.buffer[-400:]!r}")
            return
        repl.buffer = ""
        repl.send("/triage 开始排查\r")
        if not wait_buffer("/work 审阅契约") or "FIRST-PASS" in repl.buffer:
            record(name, "FAIL", f"未在调用前拦截契约；{repl.buffer[-700:]!r}")
            return
        repl.buffer = ""
        repl.send("/work triage resume\r")
        if not wait_buffer("契约尚未批准") or "FIRST-PASS" in repl.buffer:
            record(name, "FAIL", f"普通继续绕过批准；{repl.buffer[-700:]!r}")
            return
        repl.buffer = ""
        repl.send("/work\r")
        if not wait_buffer("审阅契约 triage"):
            record(name, "FAIL", f"缺少契约入口；{repl.buffer[-700:]!r}")
            return
        repl.send("\r")
        if not wait_buffer("开始排查", "批准并开始", "暂不批准"):
            record(name, "FAIL", f"缺少契约详情或批准动作；{repl.buffer[-700:]!r}")
            return
        repl.buffer = ""
        repl.send("\r")
        if not wait_buffer("FIRST-PASS", "自动续跑", "SECOND-PASS", "达到轮次上限", timeout=20):
            record(name, "FAIL", f"批准后未执行两轮并暂停；{repl.buffer[-1000:]!r}")
            return
        repl.buffer = ""
        repl.send("/default\r")
        if not wait_buffer("工作模式：default"):
            record(name, "FAIL", f"未切回默认模式；{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("/work triage resume\r")
        if not wait_buffer("已继续模式任务", "DONE-MARK", "工作模式 triage 已完成", timeout=20):
            record(name, "FAIL", f"未恢复自定义任务并真正续跑；{repl.buffer[-900:]!r}")
            return
        repl.buffer = ""
        repl.send("/work\r")
        if not wait_buffer("已保存模式 triage：completed", "解除模式任务 triage"):
            record(name, "FAIL", f"未展示完成记录与解除入口；{repl.buffer[-900:]!r}")
            return
        repl.buffer = ""
        repl.send("\x1b")
        if not wait_buffer("输入 / 查看常用操作"):
            record(name, "FAIL", f"面板未返回输入框；{repl.buffer[-500:]!r}")
            return
        record(name, "PASS", "未批准不发模型、面板批准、自动续跑、额度暂停、跨模式显式恢复、完成记录")
    finally:
        repl.close()


def _set_config_section(path: Path, section: str, values: dict[str, object]) -> None:
    """只在指定 TOML 段内写入键值，保留其余段与既有内容。"""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    header = f"[{section}]"
    try:
        start = lines.index(header)
    except ValueError:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(header)
        start = len(lines) - 1
    end = next((i for i in range(start + 1, len(lines)) if lines[i].strip().startswith("[")), len(lines))
    for key, value in values.items():
        rendered = f"{key} = {json.dumps(value)}"
        for i in range(start + 1, end):
            if re.match(rf"^\s*{re.escape(key)}\s*=", lines[i]):
                lines[i] = rendered
                break
        else:
            lines.insert(end, rendered)
            end += 1
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class _E2EServiceHandler(BaseHTTPRequestHandler):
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
        if server.token and self.headers.get("Authorization") != f"Bearer {server.token}":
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
        server.calls.append(method)
        if method == "handshake":
            result = {
                "protocol": "aaa-memory-service", "protocol_version": 1,
                "server": {"name": "e2e-memory", "version": "1.0.0"},
                "capabilities": ["recall", "health", "status"],
                "limits": {"max_request_bytes": 1024 * 1024},
            }
        elif method == "health":
            result = {"status": "ok"}
        elif method == "status":
            result = {"state": "ready"}
        elif method in ("recall", "observe"):
            result = []
        else:
            self._send(200, {"jsonrpc": "2.0", "id": request.get("id"),
                             "error": {"code": -32601, "message": "method not found"}})
            return
        self._send(200, {"jsonrpc": "2.0", "id": request.get("id"), "result": result})


def memory_governance_case(record, make_home) -> None:
    """P3.1 真实渠道记忆治理闭环：服务记录 -> 引擎切换 -> 对话写入召回 -> 用户认知治理。"""
    name = "P3.1 真实渠道记忆治理（PTY）"
    home = make_home()
    work = _tempdir("aaa-ws-")
    config = agent_dir(home) / "config.toml"
    _set_config_section(config, "memory", {"source": "off", "user_id": "default"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), _E2EServiceHandler)
    server.token = "e2e-token-only"  # type: ignore[attr-defined]
    server.calls = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    endpoint = f"http://127.0.0.1:{server.server_address[1]}"
    repl = None
    try:
        repl = PtyRepl(home, work, bootstrap=None)
        if not repl.wait_for("❯", timeout=20):
            record(name, "FAIL", f"REPL 未就绪；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send(f"/memory service add e2e {endpoint} --auth bearer --token e2e-token-only\r")
        if not repl.wait_for("已保存第三方记忆服务", timeout=15):
            record(name, "FAIL", f"/memory service add 未保存；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("/memory service list\r")
        if not repl.wait_for("token=已设置", timeout=10):
            record(name, "FAIL", f"/memory service list 未显示服务记录；尾部：{repl.buffer[-500:]!r}")
            return
        if "e2e" not in repl.buffer or "e2e-token-only" in repl.buffer:
            record(name, "FAIL", f"/memory service list 泄漏 token 或未列服务；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("/memory service test e2e\r")
        if not repl.wait_for("握手成功", timeout=15):
            record(name, "FAIL", f"/memory service test 未握手；尾部：{repl.buffer[-500:]!r}")
            return
        if "handshake" not in server.calls or "health" not in server.calls:
            record(name, "FAIL", f"mock 服务未收到握手/健康检查：{server.calls}")
            return

        repl.buffer = ""
        repl.send("/memory engine external:miniviking\r")
        if not repl.wait_for("已保存", timeout=10):
            record(name, "FAIL", f"/memory engine 未保存；尾部：{repl.buffer[-500:]!r}")
            return
        if repl.wait_for("开启完整能力", timeout=2):
            repl.send("\x1b[B\r")  # 否：跳过在线安装，保留离线可测路径
            repl.wait_for("已跳过", timeout=10)
        repl.close()
        repl = None

        repl = PtyRepl(home, work, bootstrap=None)
        if not repl.wait_for("❯", timeout=20):
            record(name, "FAIL", f"重启后 REPL 未就绪；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("/memory cognition list\r")
        if not repl.wait_for("用户认知", timeout=20):
            record(name, "FAIL", f"重启后记忆引擎未生效；尾部：{repl.buffer[-500:]!r}")
            return

        memories = home / ".aaa" / "engine" / "vault" / "default" / "default" / "agents" / "amaterasu" / "memories"
        before = {p for p in memories.rglob("*.md")} if memories.exists() else set()
        repl.buffer = ""
        repl.send(
            '请调用 viking_remember 工具写入记忆，title 为「用户偏好E2E」，'
            'content 为「用户偏好简洁的架构设计。」。调用成功后只回复 DONE。\r'
        )
        if not repl.wait_for("DONE", timeout=180):
            record(name, "FAIL", f"真实渠道未完成记忆写入；尾部：{repl.buffer[-600:]!r}")
            return
        repl.buffer = ""
        if not repl.wait_for("输入 / 查看常用操作", timeout=60):
            record(name, "FAIL", f"真实渠道回答后未回到空闲；尾部：{repl.buffer[-600:]!r}")
            return
        new_files = []
        deadline = time.time() + 20
        while time.time() < deadline:
            new_files = [p for p in memories.rglob("*.md")] if memories.exists() else []
            new_files = [p for p in new_files if p not in before]
            if new_files:
                break
            time.sleep(0.2)
        if not new_files:
            record(name, "FAIL", f"真实渠道未调用 viking_remember 落盘；尾部：{repl.buffer[-600:]!r}")
            return
        path = new_files[0]
        uri = f"viking://default/default/agents/amaterasu/memories/{path.relative_to(memories).as_posix()}"

        repl.buffer = ""
        repl.send(f"/memory cognition promote {uri}\r")
        if not repl.wait_for("确认将", timeout=10):
            record(name, "FAIL", f"/memory cognition promote 未请求确认；尾部：{repl.buffer[-500:]!r}")
            return
        repl.send("\x1b[A\r")  # 确认提升
        if not repl.wait_for("已提升", timeout=15):
            record(name, "FAIL", f"用户认知提升失败；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("/memory cognition list\r")
        if not repl.wait_for("用户认知（", timeout=10) or "用户偏好E2E" not in repl.buffer:
            record(name, "FAIL", f"用户认知列表未显示提升项；尾部：{repl.buffer[-500:]!r}")
            return

        repl.buffer = ""
        repl.send("/memory access contribute off\r")
        if not repl.wait_for("贡献=关", timeout=10):
            record(name, "FAIL", f"/memory access 关闭贡献失败；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("/memory access contribute on\r")
        if not repl.wait_for("贡献=开", timeout=10):
            record(name, "FAIL", f"/memory access 恢复贡献失败；尾部：{repl.buffer[-500:]!r}")
            return

        repl.buffer = ""
        repl.send("/memory block add E2E禁词\r")
        if not repl.wait_for("已更新禁记词表", timeout=10):
            record(name, "FAIL", f"/memory block add 失败；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("/memory block list\r")
        if not repl.wait_for("E2E禁词", timeout=10):
            record(name, "FAIL", f"/memory block list 未显示禁词；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("/memory block remove E2E禁词\r")
        if not repl.wait_for("已更新禁记词表", timeout=10):
            record(name, "FAIL", f"/memory block remove 失败；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("/memory block list\r")
        if not repl.wait_for("禁记词表为空", timeout=10):
            record(name, "FAIL", f"/memory block list 未清空；尾部：{repl.buffer[-500:]!r}")
            return

        target = work / "cognition-export.json"
        repl.buffer = ""
        repl.send(f"/memory cognition export {target}\r")
        if not repl.wait_for("已导出", timeout=10) or not target.exists():
            record(name, "FAIL", f"/memory cognition export 失败；尾部：{repl.buffer[-500:]!r}")
            return
        record(name, "PASS", "第三方服务登记测试、共享 miniviking 切换、真实对话写入、用户认知提升/列表/权限/禁记/导出全通")
    finally:
        if repl is not None:
            repl.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def model_governance_case(record):
    """P5 真实终端主路径：/provide 标嵌入模型与维度、/model list 交互编表、/model deep 持久化跨重启、清空在用 deep 自动回退。"""
    name = "P5.1 四层模型治理与 /provide + /model 交互（PTY）"
    home = _tempdir("aaa-pty-gov-")
    work = _tempdir("aaa-pty-gov-work-")
    agent_dir(home).mkdir(parents=True)
    # 初始不预写任何模型表；alpha/embed-a 尚未标记为 embedding，由 /provide 交互配置
    (agent_dir(home) / "secret.yaml").write_text(
        "version: 2\n"
        "default:\n"
        "  provider: alpha\n"
        "  model: chat-a\n"
        "providers:\n"
        "  alpha:\n"
        "    name: Alpha\n"
        "    api: openai\n"
        "    base_url: http://127.0.0.1:1/v1\n"
        "    api_key: dummy\n"
        "    models:\n"
        "      - id: chat-a\n"
        "        context_window: 128000\n"
        "      - id: embed-a\n"
        "  beta:\n"
        "    name: Beta\n"
        "    api: openai-completions\n"
        "    base_url: http://127.0.0.1:2/v1\n"
        "    api_key: dummy\n"
        "    models:\n"
        "      - id: chat-b\n"
        "        context_window: 128000\n",
        encoding="utf-8",
    )
    (agent_dir(home) / "config.toml").write_text("[ui]\nbanner_enabled = false\n", encoding="utf-8")
    bootstrap = """
from aaa.cli.app import main
from aaa.model.catalog import Catalog
from fixtures import FakeModel, text
Catalog.build = lambda *args, **kwargs: FakeModel([text("ok")])
"""
    repl = PtyRepl(home, work, bootstrap=bootstrap + "\nmain()\n")
    try:
        if not repl.wait_for("default:chat-a", 15):
            record(name, "FAIL", f"启动状态条未显示 default:chat-a；尾部：{repl.buffer[-500:]!r}")
            return

        # 1) /provide 交互把 alpha/embed-a 标为 embedding 并设置维度 1024
        repl.buffer = ""
        repl.send("/provide\r")
        if not repl.wait_for("编辑哪个渠道", 10):
            record(name, "FAIL", f"/provide 未打开渠道菜单；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("\r")  # 选中 alpha
        if not repl.wait_for("设置模型种类与维度", 10):
            record(name, "FAIL", f"/provide 未展示渠道操作菜单；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("\x1b[B\r")  # 选中「设置模型种类与维度」
        if not repl.wait_for("embed-a", 10):
            record(name, "FAIL", f"未进入模型种类列表；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("\x1b[B\r")  # 选中 embed-a
        if not repl.wait_for("embedding（向量嵌入模型）", 10):
            record(name, "FAIL", f"未进入模型种类选择；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("\x1b[B\r")  # 选中 embedding
        if not repl.wait_for("嵌入维度", 10):
            record(name, "FAIL", f"未提示输入嵌入维度；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("1024\r")
        if not repl.wait_for("dim=1024", 10):
            record(name, "FAIL", f"嵌入维度未更新到列表；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("\x1b[B\x1b[B\r")  # 选中「完成并保存」（现有默认模型仍有效，直接写盘）
        if not repl.wait_for("已保存", 10):
            record(name, "FAIL", f"/provide 保存失败；尾部：{repl.buffer[-500:]!r}")
            return

        # 2) /model list embedding 交互添加 alpha/embed-a
        repl.buffer = ""
        repl.send("/model list embedding\r")
        if not repl.wait_for("添加模型", 10):
            record(name, "FAIL", f"/model list embedding 未打开表菜单；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("\r")  # 选中「＋ 添加模型」
        if not repl.wait_for("alpha/embed-a", 10):
            record(name, "FAIL", f"embedding 候选未出现 alpha/embed-a；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("\r")  # 选中 alpha/embed-a
        if not repl.wait_for("已保存", 10):
            record(name, "FAIL", f"embedding 表保存失败；尾部：{repl.buffer[-500:]!r}")
            return
        time.sleep(0.2)
        repl.send("\x1b")  # 返回主 REPL
        time.sleep(0.3)

        # 3) /model list deep 交互添加 beta/chat-b（high）
        repl.buffer = ""
        repl.send("/model list deep\r")
        if not repl.wait_for("管理清单表：deep", 10):
            record(name, "FAIL", f"/model list deep 未打开表菜单；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("\r")  # 选中「＋ 添加模型」
        if not repl.wait_for("beta/chat-b", 10):
            record(name, "FAIL", f"deep 候选未出现 beta/chat-b；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("\x1b[B\r")  # 选中 beta/chat-b
        if not repl.wait_for("思考强度", 10):
            record(name, "FAIL", f"未进入思考强度选择；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        # THINKING_LEVELS: default(0), off(1), on(2), minimal(3), low(4), medium(5), high(6)
        repl.send("\x1b[B\x1b[B\x1b[B\x1b[B\x1b[B\x1b[B\r")
        if not repl.wait_for("已保存", 10):
            record(name, "FAIL", f"deep 表保存失败；尾部：{repl.buffer[-500:]!r}")
            return
        time.sleep(0.2)
        repl.send("\x1b")  # 返回主 REPL
        time.sleep(0.3)

        # 4) /model list show 与 /model types show 验证展示
        repl.buffer = ""
        repl.send("/model list show\r")
        if not repl.wait_for("alpha/embed-a", 10):
            record(name, "FAIL", f"/model list show 未展示 embedding 表；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("/model types show\r")
        if not repl.wait_for("knowledge_embed", 10):
            record(name, "FAIL", f"/model types show 未展示嵌入角色；尾部：{repl.buffer[-500:]!r}")
            return

        # 5) /model deep 持久化切换，状态条立即更新为 deep:chat-b ◕（high 圆形水位）
        repl.buffer = ""
        repl.send("/model deep\r")
        if not (repl.wait_for("deep:chat-b", 10) and repl.wait_for("◕", 5)):
            record(name, "FAIL", f"/model deep 切换后状态条未更新；尾部：{repl.buffer[-500:]!r}")
            return
        repl.buffer = ""
        repl.send("/model info\r")
        if not repl.wait_for("当前模型 beta/chat-b", 10):
            record(name, "FAIL", f"/model info 输出异常；尾部：{repl.buffer[-500:]!r}")
            return
    finally:
        repl.close()

    # 6) 重启新窗口：应持久保持 deep:chat-b ◕；再经 /model list deep 清空在用 deep 自动退回 default:chat-a
    repl2 = PtyRepl(home, work, bootstrap=bootstrap + "\nmain()\n")
    try:
        if not (repl2.wait_for("deep:chat-b", 15) and repl2.wait_for("◕", 5)):
            record(name, "FAIL", f"重启后未持久保持 deep:chat-b ◕；尾部：{repl2.buffer[-500:]!r}")
            return
        repl2.buffer = ""
        repl2.send("/model list deep\r")
        if not repl2.wait_for("清空此表", 10):
            record(name, "FAIL", f"重启后 /model list deep 未显示清空此表；尾部：{repl2.buffer[-500:]!r}")
            return
        repl2.buffer = ""
        # 菜单项：0=[主] beta/chat-b, 1=＋ 添加模型, 2=清空此表
        repl2.send("\x1b[B\x1b[B\r")
        if not repl2.wait_for("已自动退回 DEFAULT 表", 10):
            record(name, "FAIL", f"清空在用 deep 未提示自动退回 default；尾部：{repl2.buffer[-500:]!r}")
            return
        time.sleep(0.2)
        repl2.send("\x1b")  # 返回主 REPL，核对状态条已回到 default:chat-a
        if not repl2.wait_for("default:chat-a", 10):
            record(name, "FAIL", f"清空在用 deep 后状态条未回到 default:chat-a；尾部：{repl2.buffer[-500:]!r}")
            return
        record(
            name,
            "PASS",
            "/provide 标嵌入与维度、/model list 交互编表、/model deep 切换跨重启、清空在用 deep 安全退回全通",
        )
    finally:
        repl2.close()


def passthrough_case(record) -> None:
    """P2.17：`>` 透传。流式输出、退出码、输出进下一条消息且不被展开、`> cd` 迁移、权限面绕过、
    运行中与审批待决时拒绝、Ctrl-C 杀进程组、启动参数不直达透传。"""
    import subprocess

    name = "P2.17 `>` 透传（PTY）"
    home, work = _home(), _tempdir("aaa-ws-")
    (work / "sub").mkdir()
    (work / "AGENTS.md").write_text("根目录约定", encoding="utf-8")
    (work / "sub" / "AGENTS.md").write_text("子目录约定", encoding="utf-8")
    bypass = work / "sub" / "bypass.txt"
    approved, approved_alt, approved_split = (work / "approved.txt", work / "approved-alt.txt",
                                              work / "approved-split.txt")
    positional = work / "positional.txt"
    secret = agent_dir(home) / "secret.yaml"
    secret.write_text(json.dumps({
        "version": 2,
        "default": {"provider": "offline", "model": "fixture"},
        "providers": {"offline": {
            "api": "openai-completions", "base_url": "http://127.0.0.1:1/v1",
            "api_key": "offline", "models": [{"id": "fixture"}],
        }},
    }), encoding="utf-8")
    state_file = work / "model-state.json"
    release, started = work / "release", work / "slow-started"
    bootstrap = f"""
import json, time
from pathlib import Path
from aaa.cli.app import main
from aaa.model.catalog import Catalog
from fixtures import FakeModel, text, tool_call

class Model(FakeModel):
    def __init__(self):
        super().__init__([])
        self.fired = set()

    def _reply(self, kwargs):
        user = [m.content for m in kwargs["messages"] if m.role == "user"][-1]
        system = "\\n".join(str(m.content) for m in kwargs["messages"] if m.role == "system")
        Path({str(state_file)!r}).write_text(
            json.dumps({{"user": user, "system": system}}, ensure_ascii=False), encoding="utf-8")
        return text("model-done")

    def invoke(self, **kwargs):
        user = [m.content for m in kwargs["messages"] if m.role == "user"][-1]
        # 每个触发词只发一次写文件的工具调用：批准后模型的下一次回复是纯文本。
        writes = {{"write-now": {str(approved)!r}, "write-now-alt": {str(approved_alt)!r},
                  "write-now-split": {str(approved_split)!r}}}
        if user in writes and user not in self.fired:
            self.fired.add(user)
            return tool_call("write_file", {{"path": writes[user], "content": user}})
        if user == "slow-turn":
            # 运行中拒绝的用例：卡住这一轮，直到测试放行。
            Path({str(started)!r}).touch()
            deadline = time.monotonic() + 30
            while not Path({str(release)!r}).exists() and time.monotonic() < deadline:
                time.sleep(.02)
        return self._reply(kwargs)

Catalog.build = lambda *args, **kwargs: Model()
Catalog.title_model = lambda *args, **kwargs: FakeModel([text("title")])
"""

    def model_state() -> dict:
        return json.loads(state_file.read_text(encoding="utf-8"))

    # read-only 加 hitl：任何写入都要审批。透传不受其约束，审批待决时也拦得住透传。
    repl = PtyRepl(
        home, work,
        bootstrap=bootstrap + "\nmain(['--permission', 'read-only', '--approval', 'hitl'])\n",
        controlling=True,
    )

    def settle() -> None:
        """等输入框回到空闲态：右下角的空闲提示在下一次重绘时出现。"""
        repl.buffer = ""
        assert repl.wait_for("输入 / 查看常用操作", 8), repl.buffer[-1600:]

    def refuse_while_approving(trigger: str, draft_keys: str, target: Path, *, split: bool = False) -> None:
        """审批待决时提交 `>` 草稿：只提示、不拒绝审批；清掉草稿后仍能批准。

        `split` 为真时把 Alt+Enter 的两个键分两次写入、中间隔一会儿，模拟网络或终端抖动。
        """
        settle()
        repl.send(f"{trigger}\r")
        assert repl.wait_for("审批待处理", 10), repl.buffer[-1600:]
        time.sleep(0.6)  # 审批挂载后有 500 ms 防误触窗口。
        repl.buffer = ""
        repl.send(f"> echo must-not-run{draft_keys[:1] if split else draft_keys}")
        if split:
            time.sleep(0.6)  # 越过 prompt_toolkit 0.5s 逃逸超时，让 0.2s 延迟拒绝窗口真正起作用。
            repl.send(draft_keys[1:])
        assert repl.wait_for("运行中不能执行透传", 8), repl.buffer[-1600:]
        assert "已拒绝" not in repl.buffer, "提交透传把待决审批拒掉了\n" + repl.buffer[-1600:]
        repl.send("\x03")  # 清掉留在输入框里的草稿
        time.sleep(0.6)
        repl.buffer = ""
        repl.send("\r")
        assert repl.wait_for("model-done", 10), repl.buffer[-1600:]
        assert target.read_text(encoding="utf-8") == trigger, f"审批没有留在待决状态：{target.name}"

    try:
        assert repl.wait_for("❯", 15), repl.buffer[-1200:]
        repl.buffer = ""
        repl.send("> printf 'PASSTHROUGH-%s\\n' ok\r")
        assert repl.wait_for("PASSTHROUGH-ok", 8), repl.buffer[-1600:]
        settle()
        repl.send("> sh -c 'exit 3'\r")
        assert repl.wait_for("退出码 3", 8), repl.buffer[-1600:]

        # 输出随下一条普通消息进上下文，输出里的技能名与文件不被展开；此时项目约定还是根目录的。
        settle()
        repl.send("> printf 'CTX-%s \\044code-review \\100AGENTS.md\\n' marker\r")
        assert repl.wait_for("CTX-marker", 8), repl.buffer[-1600:]
        settle()
        repl.send("hello-model\r")
        assert repl.wait_for("model-done", 8), repl.buffer[-1600:]
        first = model_state()
        assert "根目录约定" in first["system"], first["system"][-800:]
        assert "<shell_output>" in first["user"] and "$code-review @AGENTS.md" in first["user"], first["user"][-800:]
        assert "<skill name=" not in first["user"] and "<file path=" not in first["user"], first["user"][-800:]

        # 裸 cd：会话目录迁移，后续命令在新目录执行，项目约定随重建切换。
        settle()
        repl.send("> cd sub\r")
        assert repl.wait_for("会话已切换到", 8), repl.buffer[-1600:]
        settle()
        repl.send("> pwd | tr a-z A-Z\r")
        assert repl.wait_for("/SUB", 8), repl.buffer[-1600:]
        settle()
        repl.send("after-move\r")
        assert repl.wait_for("model-done", 8), repl.buffer[-1600:]
        moved = model_state()
        assert "子目录约定" in moved["system"], moved["system"][-800:]
        assert "根目录约定" not in moved["system"], moved["system"][-800:]

        # 模型运行中拒绝透传，模型轮不被打断。触发词前面不能留着待发的透传记录，否则会拼进这条消息。
        settle()
        repl.send("slow-turn\r")
        deadline = time.time() + 8
        while not started.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert started.exists(), "模型轮没有启动\n" + repl.buffer[-1600:]
        repl.buffer = ""
        repl.send("> echo must-not-run\r")
        assert repl.wait_for("运行中不能执行透传", 8), repl.buffer[-1600:]
        release.touch()
        assert repl.wait_for("model-done", 15), repl.buffer[-1600:]
        assert model_state()["user"] == "slow-turn", model_state()["user"][-400:]

        # 审批待决时提交透传：回车、Alt+Enter、分两次到达的 Alt+Enter 都只提示，不拒绝审批。
        refuse_while_approving("write-now", "\r", approved)
        refuse_while_approving("write-now-alt", "\x1b\r", approved_alt)
        refuse_while_approving("write-now-split", "\x1b\r", approved_split, split=True)

        # 透传不经权限面：read-only 加 hitl 下直接写入，不弹审批。没有输出的命令靠摘要行判断做完。
        settle()
        repl.buffer = ""
        repl.send(f"> touch {bypass}\r")
        assert repl.wait_for("退出码 0", 8), repl.buffer[-1600:]
        assert bypass.is_file(), "read-only 档下透传没有写成功"
        assert "审批待处理" not in repl.buffer, "透传触发了审批"

        # Ctrl-C 停掉整组子进程，aaa 不退出。锚点用命令输出而非敲入的原文，确保处理器已在运行。
        settle()
        repl.send("> sh -c 'echo BE-GUN | tr -d -; sleep 31.4159'\r")
        assert repl.wait_for("BEGUN", 8), repl.buffer[-1600:]
        repl.buffer = repl.buffer.partition("BEGUN")[2]
        repl.send("\x03")
        assert repl.wait_for("已取消", 8), repl.buffer[-1600:]
        time.sleep(0.3)
        leftover = subprocess.run(["pgrep", "-f", "sleep 31.4159"], capture_output=True)
        assert leftover.returncode != 0, "被取消的命令仍有进程存活"
        settle()
        repl.send("> printf 'STILL-%s\\n' alive\r")
        assert repl.wait_for("STILL-alive", 8), repl.buffer[-1600:]
    except AssertionError as exc:
        record(name, "FAIL", str(exc))
        return
    finally:
        repl.close()

    # 启动参数里的消息不是从输入框敲的：`>` 开头按普通消息发给模型，不进透传。
    startup = f"> touch {positional}"
    repl = PtyRepl(home, work, bootstrap=bootstrap + f"\nmain([{startup!r}])\n", controlling=True)
    try:
        assert repl.wait_for("model-done", 15), repl.buffer[-1600:]
        assert not positional.exists(), "启动参数以 `>` 开头被当成透传执行了"
        assert model_state()["user"] == startup, model_state()["user"][-400:]
    except AssertionError as exc:
        record(name, "FAIL", str(exc))
        return
    finally:
        repl.close()
    record(name, "PASS", "流式输出、退出码、输出进上下文且不被展开、cd 迁移、权限面绕过、运行中与审批待决拒绝、Ctrl-C 杀组、启动参数不直达")


def unsandboxed_approval_case(record) -> None:
    """P0-4.2 & P0-4.4（PTY）：白话审批卡片、500ms 防误触可见反馈与无系统隔离本会话放行。"""
    name = "P0-4.2/4.4 审批防误触与无隔离会话放行（PTY）"
    home = _home()
    work = _tempdir("aaa-unsb-ws-")
    f1, f2 = work / "first.txt", work / "second.txt"
    secret = agent_dir(home) / "secret.yaml"
    secret.write_text(json.dumps({
        "version": 2,
        "default": {"provider": "offline", "model": "fixture"},
        "providers": {"offline": {
            "api": "openai-completions", "base_url": "http://127.0.0.1:1/v1",
            "api_key": "offline", "models": [{"id": "fixture"}],
        }},
    }), encoding="utf-8")
    secret.chmod(0o600)
    (agent_dir(home) / "config.toml").write_text(
        '[boundary]\ndefault_mode = "workspace-write"\ndefault_approval = "on-request"\n',
        encoding="utf-8",
    )
    bootstrap = f"""
from aaa.cli.app import main
from aaa.model.catalog import Catalog
from aaa.sandbox import SandboxProbe, SandboxResult, SandboxUnavailableError
import aaa.sandbox as sandbox_mod
import aaa.cli.state as state_mod
from fixtures import FakeModel, text, tool_call

class FakeNoSandbox:
    def probe(self):
        return SandboxProbe(available=False, backend=None, reason="测试模拟无隔离", hint="安装 bwrap")
    def wrap_argv(self, argv, *, cwd, policy):
        raise SandboxUnavailableError("测试模拟无隔离")
    def run(self, argv, *, cwd, policy, env=None, stdin=None, timeout=None, cancel_check=None):
        return SandboxResult(status="unavailable", reason="测试模拟无隔离")

sandbox_mod.default_sandbox = lambda: FakeNoSandbox()
state_mod.default_sandbox = lambda: FakeNoSandbox()

class Scripted(FakeModel):
    queue = [
        tool_call("run_shell_command", {{"args": ["/usr/bin/touch", {str(f1)!r}]}}),
        tool_call("run_shell_command", {{"args": ["/usr/bin/touch", {str(f2)!r}]}}),
        text("unsb-done-1"),
        tool_call("run_shell_command", {{"args": ["rm", "-rf", "."]}}),
        text("unsb-done-2"),
    ]
    def __init__(self):
        super().__init__([])
        self.script = self.queue

Catalog.build = lambda *args, **kwargs: Scripted()
Catalog.title_model = lambda *args: FakeModel([text("UNSB")])
main()
"""
    repl = PtyRepl(home, work, bootstrap=bootstrap)
    try:
        if not repl.wait_for("无系统隔离", timeout=10):
            record(name, "FAIL", f"首屏未显示无系统隔离告警；尾部：{repl.buffer[-400:]!r}")
            return
        repl.buffer = ""
        repl.send("运行命令\r")
        if not repl.wait_for("审批待处理", timeout=10):
            record(name, "FAIL", f"未出现审批卡片；尾部：{repl.buffer[-500:]!r}")
            return
        if not repl.wait_for("确认操作：执行命令", timeout=5):
            record(name, "FAIL", f"审批主标题未白话化；尾部：{repl.buffer[-500:]!r}")
            return
        if "本会话信任常规命令执行（无系统隔离）" not in repl.buffer:
            record(name, "FAIL", f"缺少无隔离本会话放行选项；尾部：{repl.buffer[-500:]!r}")
            return
        # 500ms 防误触期内立刻按 Enter：无副作用且给出可见提示。
        repl.send("\r")
        if not repl.wait_for("防误触保护中", timeout=2):
            record(name, "FAIL", f"500ms 内按 Enter 无可见等待反馈；尾部：{repl.buffer[-500:]!r}")
            return
        if f1.exists():
            record(name, "FAIL", "500ms 防误触期内命令不应执行")
            return
        # 等防误触结束后选择第 2 项「本会话信任常规命令执行（无系统隔离）」。
        time.sleep(0.55)
        repl.buffer = ""
        repl.send("\x1b[B\r")
        if not repl.wait_for("unsb-done-1", timeout=10):
            record(name, "FAIL", f"本会话放行后第一轮未完成；尾部：{repl.buffer[-500:]!r}")
            return
        if not (f1.exists() and f2.exists()):
            record(name, "FAIL", f"两条常规命令应直接完成：f1={f1.exists()} f2={f2.exists()}")
            return
        if not repl.wait_for("无系统隔离 · 已放行", timeout=5):
            record(name, "FAIL", f"顶线或状态条未持续显示已放行告警；尾部：{repl.buffer[-500:]!r}")
            return
        # 第二轮尝试关键路径删除，仍必须拦截询问且不提供本会话放行选项。
        repl.buffer = ""
        repl.send("清理当前目录\r")
        if not repl.wait_for("审批待处理", timeout=10):
            record(name, "FAIL", f"开启放行后关键路径删除未被拦截；尾部：{repl.buffer[-500:]!r}")
            return
        if "本会话信任常规命令执行" in repl.buffer:
            record(name, "FAIL", "关键路径删除审批不应提供本会话放行选项")
            return
        time.sleep(0.55)
        repl.send("\x1b")
        if repl.wait_for("已拒绝", timeout=10) and work.exists():
            record(name, "PASS", "白话审批、500ms 防误触可见反馈、本会话放行持续告警且关键路径仍硬拦")
        else:
            record(name, "FAIL", f"拒绝关键路径删除未生效；尾部：{repl.buffer[-500:]!r}")
    finally:
        repl.close()


def newline_hint_case(record) -> None:
    """SSH 环境下显示 Ctrl+J 换行提示且 Ctrl+J 实际插入换行不提前提交。"""
    name = "PTY-newline-hint"
    home = _home()
    work = _tempdir("aaa-nl-work-")
    secret = agent_dir(home) / "secret.yaml"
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
from fixtures import FakeModel, text
from aaa.cli.app import main
from aaa.model.catalog import Catalog

class EchoModel(FakeModel):
    def __init__(self):
        super().__init__([text("MULTILINE_OK")])
    def _next(self, messages, **kwargs):
        last = ""
        for msg in reversed(messages or ()):
            if getattr(msg, "role", None) == "user":
                last = str(getattr(msg, "content", "") or "")
                break
        if "line-a\\nline-b" in last:
            return text("MULTILINE_OK")
        return text("UNEXPECTED:" + repr(last))

Catalog.build = lambda *args, **kwargs: EchoModel()
Catalog.title_model = lambda *args: FakeModel([text("NL")])
main()
"""
    repl = PtyRepl(
        home, work, bootstrap=bootstrap,
        extra_env={"SSH_TTY": "/dev/pts/1", "TERM_PROGRAM": "iTerm.app"},
    )
    try:
        if not repl.wait_for("输入 / 查看常用操作 · Ctrl+J 换行", timeout=10):
            record(name, "FAIL", f"SSH 环境下未显示 Ctrl+J 换行提示；尾部：{repl.buffer[-400:]!r}")
            return
        repl.buffer = ""
        repl.send("line-a\x0aline-b\r")
        if repl.wait_for("MULTILINE_OK", timeout=10):
            record(name, "PASS", "SSH 环境显示 Ctrl+J 换行提示并成功提交多行输入")
        else:
            record(name, "FAIL", f"Ctrl+J 多行输入未正确提交；尾部：{repl.buffer[-500:]!r}")
    finally:
        repl.close()
