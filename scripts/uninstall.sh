#!/bin/sh
# aaa 卸载脚本：移除 uv 工具安装并彻底清理 ~/.aaa 数据目录。
# 用法：sh uninstall.sh [-y|--yes]
set -eu

PACKAGE="amaterasu-agno-agent"
YES=0

usage() {
    cat <<'EOF'
用法: uninstall.sh [选项]

  -y, --yes    跳过确认直接卸载（非交互环境必须）

已安装 aaa 时可直接运行命令：aaa uninstall [--yes]

环境变量:
  AAA_BASE_HOME  自定义数据根目录（默认 ~/.aaa）
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        -y|--yes) YES=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "未知参数: $1" >&2; usage >&2; exit 2 ;;
    esac
done

PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
export PATH

HOME_DIR="${AAA_BASE_HOME:-$HOME/.aaa}"
case "$HOME_DIR" in
    "~") HOME_DIR="$HOME" ;;
    "~/"*) HOME_DIR="$HOME/${HOME_DIR#\~/}" ;;
esac

# 解析符号链接，确认显示与删除的是真实目录。
resolve_path() {
    p="$1"
    while [ -L "$p" ]; do
        d=$(dirname "$p")
        l=$(readlink "$p")
        case "$l" in
            /*) p="$l" ;;
            *) p="$d/$l" ;;
        esac
    done
    printf '%s\n' "$p"
}

TARGET=$(resolve_path "$HOME_DIR")
if [ -z "$TARGET" ] || [ "$TARGET" = "/" ] || [ "$TARGET" = "${HOME:-}" ]; then
    echo "拒绝删除不安全的目录：$TARGET" >&2
    exit 1
fi

UV=""
if command -v uv >/dev/null 2>&1; then
    UV=$(command -v uv)
fi

AAA_BIN=""
if command -v aaa >/dev/null 2>&1; then
    AAA_BIN=$(command -v aaa)
fi
TOOL_DIR=""
if [ -n "$UV" ]; then
    TOOL_DIR=$("$UV" tool dir 2>/dev/null || true)
    if [ -z "$AAA_BIN" ] && [ -n "$TOOL_DIR" ]; then
        BIN=$("$UV" tool dir --bin 2>/dev/null || true)
        if [ -n "$BIN" ] && [ -x "$BIN/aaa" ]; then
            AAA_BIN="$BIN/aaa"
        fi
    fi
fi
TOOL_INSTALLED=0
if [ -n "$TOOL_DIR" ] && [ -d "$TOOL_DIR/$PACKAGE" ]; then
    TOOL_INSTALLED=1
fi

DATA_EXISTS=0
if [ -e "$HOME_DIR" ] || [ -L "$HOME_DIR" ]; then
    DATA_EXISTS=1
fi
CACHE_ROOT="${TMPDIR:-/tmp}"
CACHE_ROOT="${CACHE_ROOT%/}"
[ -n "$CACHE_ROOT" ] || CACHE_ROOT="/tmp"
CACHE_DIR="$CACHE_ROOT/aaa-render"
CACHE_EXISTS=0
if [ -e "$CACHE_DIR" ] || [ -L "$CACHE_DIR" ]; then
    CACHE_EXISTS=1
fi

if [ "$DATA_EXISTS" = 0 ] && [ "$TOOL_INSTALLED" = 0 ] && [ "$CACHE_EXISTS" = 0 ] && [ -z "$AAA_BIN" ]; then
    echo "未发现 aaa 的安装或数据，无需卸载。"
    exit 0
fi

if [ "$YES" != 1 ]; then
    if ! ( : </dev/tty ) 2>/dev/null; then
        echo "非交互环境无法确认；如确认卸载请加 --yes。" >&2
        exit 2
    fi
    echo "将删除以下内容："
    if [ "$DATA_EXISTS" = 1 ]; then
        if [ "$HOME_DIR" = "$TARGET" ]; then
            echo "  - 数据与配置目录：$HOME_DIR"
        else
            echo "  - 数据与配置目录：$HOME_DIR -> $TARGET"
        fi
    fi
    if [ "$CACHE_EXISTS" = 1 ]; then
        echo "  - 渲染缓存目录：$CACHE_DIR"
    fi
    if [ "$TOOL_INSTALLED" = 1 ]; then
        echo "  - 程序与 aaa 命令（uv 工具 $PACKAGE）"
    fi
    printf '确认卸载 aaa？[y/N] ' >/dev/tty
    answer=""
    read -r answer </dev/tty || answer=""
    case "$answer" in
        y|Y|yes|YES) ;;
        *)
            echo "已取消，未删除任何内容。"
            exit 1
            ;;
    esac
fi

# 已安装的新版命令自带完整卸载逻辑（含自定义数据目录）；旧版没有该子命令，走下方兜底。
if [ -n "$AAA_BIN" ] && [ -x "$AAA_BIN" ] && "$AAA_BIN" --help 2>/dev/null | grep -q 'uninstall'; then
    exec "$AAA_BIN" uninstall --yes
fi

status=0
if [ "$TOOL_INSTALLED" = 1 ]; then
    if ! "$UV" tool uninstall "$PACKAGE"; then
        echo "移除程序失败；可手动运行 uv tool uninstall $PACKAGE。" >&2
        status=1
    fi
elif [ -z "$UV" ] && command -v aaa >/dev/null 2>&1; then
    BIN=$(command -v aaa)
    echo "未找到 uv，无法移除 $BIN；请安装 uv 后运行 uv tool uninstall $PACKAGE。" >&2
    status=1
fi

if [ "$DATA_EXISTS" = 1 ]; then
    if ! rm -rf "$TARGET"; then
        echo "无法删除 $TARGET" >&2
        status=1
    fi
    if [ -L "$HOME_DIR" ]; then
        rm -f "$HOME_DIR" || status=1
    fi
    if [ -e "$HOME_DIR" ] || [ -L "$HOME_DIR" ]; then
        echo "删除未完成：$HOME_DIR 仍存在。" >&2
        status=1
    else
        echo "已删除 $HOME_DIR"
    fi
fi

if [ "$CACHE_EXISTS" = 1 ]; then
    if ! rm -rf "$CACHE_DIR"; then
        echo "无法删除 $CACHE_DIR" >&2
        status=1
    fi
    if [ -e "$CACHE_DIR" ] || [ -L "$CACHE_DIR" ]; then
        echo "删除未完成：$CACHE_DIR 仍存在。" >&2
        status=1
    fi
fi

if [ "$status" = 0 ]; then
    echo "aaa 已卸载。"
    echo "未删除：uv 本身、共享 uv 缓存、Linux 系统包 bubblewrap 与各仓库内的项目级 .aaa/ 目录。"
fi
exit "$status"
