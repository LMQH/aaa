"""启动参数：交互 REPL 与非交互执行共用一套解析。"""

import argparse
import sys
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from typing import List, Optional

from ..boundary.policy import APPROVAL_ON_REQUEST, APPROVAL_POLICIES, MODES

# 输出形态：interactive 进入 REPL，print 只打印正文，json 每行一个事件。
OUTPUT_MODES = ["interactive", "print", "json"]


def _package_version() -> str:
    """安装后取发行版本；源码运行回落开发版本。"""
    try:
        return version("amaterasu-agno-agent")
    except PackageNotFoundError:
        return "0.0.0+dev"


@dataclass(frozen=True)
class Options:
    message: Optional[str] = None
    # `aaa update`：升级子命令，在装配会话之前分派。
    update: bool = False
    # `aaa uninstall`：卸载子命令，在装配会话与数据迁移之前分派。
    uninstall: bool = False
    yes: bool = False
    post_install: bool = False
    output: str = "interactive"
    model: Optional[str] = None
    permission: Optional[str] = None
    approval: Optional[str] = None
    continue_session: bool = False
    resume: Optional[str] = None
    # 直接信任当前仓库的项目级可执行扩展（始终），不再询问。
    trust_repo: bool = False
    # 启动 Agent：标识由包入口解析并决定 Agent 根目录；此处保留参数供校验。
    agent: Optional[str] = None
    # 随消息发送的本地图片路径（可重复）。
    images: List[str] = field(default_factory=list)

    @property
    def interactive(self) -> bool:
        return self.output == "interactive"


def build_parser(
    default_mode: str,
    default_approval: str = APPROVAL_ON_REQUEST,
) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aaa",
        description="终端 agent harness。不带参数进入交互 REPL；`aaa update` 升级已安装版本；`aaa uninstall` 卸载并清理数据。",
    )
    parser.add_argument("--version", action="version", version=f"aaa {_package_version()}")
    parser.add_argument("--post-install", action="store_true", help="仅检查并确认安装后的数据迁移，不启动会话")
    parser.add_argument(
        "--agent", metavar="ID",
        help="启动指定 Agent；省略打开当前 Main Agent（初始为 amaterasu / Amaterasu）",
    )
    parser.add_argument("message", nargs="?", help="首条消息；非交互模式下省略则从 stdin 读取")
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "-p", "--print", dest="output", action="store_const", const="print",
        help="单轮执行，只输出正文后退出",
    )
    group.add_argument(
        "--mode", dest="output", choices=OUTPUT_MODES,
        help="输出形态：interactive / print / json",
    )
    parser.add_argument("-m", "--model", metavar="REF", help="本次使用的档位表（fast/default/deep）或模型（<渠道>/<模型>[:思考档]）")
    parser.add_argument(
        "--permission", choices=MODES, default=default_mode,
        help=f"权限模式，默认 {default_mode}",
    )
    parser.add_argument(
        "--approval", choices=APPROVAL_POLICIES, default=default_approval,
        help=f"交互偏好（hitl / on-request / never），默认 {default_approval}",
    )
    session = parser.add_mutually_exclusive_group()
    session.add_argument("-c", "--continue", dest="continue_session", action="store_true",
                         help="续接当前目录最近的 Agent 会话")
    session.add_argument("-r", "--resume", metavar="ID", help="按会话 id 或前缀续接 Agent 会话")
    parser.add_argument(
        "--image", dest="images", action="append", default=[], metavar="PATH",
        help="随消息发送本地图片（可重复）；仅支持模型多模态时有效",
    )
    parser.add_argument(
        "--trust-repo", action="store_true",
        help="信任当前仓库的项目级可执行扩展（始终），跳过交互确认",
    )
    parser.add_argument(
        "-y", "--yes", action="store_true",
        help="仅用于 `aaa uninstall`：跳过确认直接卸载",
    )
    return parser


def parse_args(
    default_mode: str,
    argv: Optional[List[str]] = None,
    *,
    default_approval: str = APPROVAL_ON_REQUEST,
) -> Options:
    args = list(sys.argv[1:] if argv is None else argv)
    # `update` / `uninstall` 只认首个位置词，其余参数照常解析。
    subcommand = args[0] if args and args[0] in ("update", "uninstall") else None
    if subcommand is not None:
        args = args[1:]
    parser = build_parser(default_mode, default_approval=default_approval)
    namespace = parser.parse_args(args)
    if namespace.yes and subcommand != "uninstall":
        parser.error("--yes 只能与 uninstall 一起使用")
    if namespace.post_install and (subcommand is not None or args != ["--post-install"]):
        parser.error("--post-install 只能单独使用")
    return Options(
        message=namespace.message,
        update=subcommand == "update",
        uninstall=subcommand == "uninstall",
        yes=namespace.yes,
        post_install=namespace.post_install,
        output=namespace.output or "interactive",
        model=namespace.model,
        permission=namespace.permission,
        approval=namespace.approval,
        continue_session=namespace.continue_session,
        resume=namespace.resume,
        trust_repo=namespace.trust_repo,
        agent=namespace.agent,
        images=list(namespace.images),
    )
