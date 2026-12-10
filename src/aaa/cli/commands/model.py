"""`/model` 命令族：主对话持久切换、第 2 层清单表（list）、第 3 层角色（roles）与能力字典（info/refresh）。"""

from __future__ import annotations

from typing import Optional

from ...model.catalog import Ambiguous, NotFound, Resolved
from ...model.governance import (
    CHAT_TABLES,
    EMBED_TABLES,
    ROLE_BY_ID,
    ROLE_MAIN,
    ROLE_MEMORY_EMBED,
    ROLE_SPECS,
    TABLE_KINDS,
    TABLE_NAMES,
    THINKING_DEFAULT,
    THINKING_LEVELS,
    ModelGovernance,
    ModelTargetUnavailableError,
    RoleBinding,
    TableEntry,
    audit_target,
    resolve_role,
    resolve_table,
    roles_by_group,
    table_names_for_kind,
)
from ...model.provider import MODEL_KIND_CHAT, describe_thinking_support
from .. import picker
from ..render import sanitize
from ..state import AppState
from ..ui import GLYPH
from .models import _refresh as _refresh_capabilities
from .models import _show as _show_capabilities
from .shared import _menu

_PICK_MANAGE_LIST = "__manage_list__"
_PICK_MANAGE_ROLES = "__manage_roles__"
_TABLE_PREFIX = "__table__:"

_ROLE_LABELS = {spec.id: spec.label for spec in ROLE_SPECS}


def _ask_thinking(state: AppState, provider: str, model_id: str, default: str = THINKING_DEFAULT) -> Optional[str]:
    """两步交互第二步：为具体 chat 模型选择思考档位（默认预选 default）。"""
    ch, mod = state.catalog.require(provider, model_id)
    api = ch.api_for(mod)
    items = []
    for level in THINKING_LEVELS:
        if level == THINKING_DEFAULT:
            label = "default（不干预，沿用模型原生默认）"
        else:
            sup = describe_thinking_support(api, model_id, level)
            tag = "已验证载荷" if sup.supported else "未验证/兼容透传"
            label = f"{level:<8} [{tag}]" + (f" {sup.note}" if sup.note else "")
        items.append(picker.Item(level, label))
    picked = _menu(
        state,
        f"选择 {provider}/{model_id} 的思考强度",
        items,
        default=default if default in THINKING_LEVELS else THINKING_DEFAULT,
        subtitle="Enter 确认 · Esc 返回",
    )
    if picked in (picker.BACK, picker.ABORT):
        return None
    return str(picked)


def _score_suffix(state: AppState, provider: str, model_id: str) -> str:
    """模型条目的 IQ 与吞吐说明，放在右侧说明列；没有数据就留空。"""
    parts = []
    score = state.catalog.intelligence(provider, model_id)
    if score is not None:
        parts.append(f"IQ {round(score)}")
    speed = state.catalog.throughput(provider, model_id)
    if speed is not None:
        parts.append(f"{round(speed)}t/s")
    return " · ".join(parts)


def _format_table_summary(state: AppState, name: str, gov: ModelGovernance) -> str:
    entries = gov.table(name).entries
    kind = TABLE_KINDS[name]
    if not entries:
        if name == "fast":
            return "未配置（自动回落 default）"
        if name == "default":
            return f"未配置（兜底 {state.secret_default_ref().display}）"
        return "未配置"
    first = entries[0]
    think = f" [{first.thinking}]" if kind == MODEL_KIND_CHAT and first.thinking != THINKING_DEFAULT else ""
    extra = f"  +{len(entries) - 1} 备选" if len(entries) > 1 else ""
    return f"{first.display}{think}{extra}"


def _print_apply_feedback(result: dict) -> None:
    if result.get("reverted_deep"):
        names = "、".join(result["reverted_deep"])
        print(f"{GLYPH['dot']} deep 表已清空，角色 {names} 已自动退回 default 表。")
    if result.get("rebuilt"):
        target = result["main_target"]
        think = f"（{target.primary.thinking}）" if target.primary.thinking != THINKING_DEFAULT else ""
        print(f"{GLYPH['ok']} 已保存并重建执行体：{target.primary.display}{think}")
    else:
        print(f"{GLYPH['ok']} 已保存。")
    if result.get("immediate_roles"):
        names = "、".join(_ROLE_LABELS.get(r, r) for r in result["immediate_roles"])
        print(f"{GLYPH['dot']} 下次调用生效：{names}")
    if result.get("restart_roles"):
        names = "、".join(_ROLE_LABELS.get(r, r) for r in result["restart_roles"])
        print(f"{GLYPH['dot']} 下次启动生效：{names}")
    for warn in result.get("warnings") or ():
        print(f"{GLYPH['dot']} 提示：{sanitize(warn)}")


def _show_tables(state: AppState) -> None:
    gov = state.settings.governance()
    secret_default = state.secret_default_ref()
    print("模型清单表（第 2 层）")
    for heading, names in (("chat 档位表", CHAT_TABLES), ("embedding 表（运行期不跨模型 fallback，重启生效）", EMBED_TABLES)):
        print(f"\n  [{heading}]")
        for name in names:
            entries = gov.table(name).entries
            print(f"    {name}: {_format_table_summary(state, name, gov)}")
            for idx, entry in enumerate(entries):
                tag = "主" if idx == 0 else f"备{idx}"
                think = f"  thinking={entry.thinking}" if TABLE_KINDS[name] == MODEL_KIND_CHAT and entry.thinking != THINKING_DEFAULT else ""
                print(f"      [{tag}] {entry.display}{think}")
            try:
                resolved = resolve_table(name, gov, state.catalog, secret_default)
                for msg in (*resolved.warnings, *audit_target(resolved, state.catalog)):
                    print(f"      ! {sanitize(msg)}")
            except ModelTargetUnavailableError:
                pass


def _edit_single_table(state: AppState, table_name: str) -> None:
    kind = TABLE_KINDS[table_name]
    while True:
        gov = state.settings.governance()
        entries = list(gov.table(table_name).entries)
        items = []
        if entries:
            items.append(picker.Item(None, "当前有序清单（首位为主模型）", header=True))
            for idx, entry in enumerate(entries):
                tag = "主" if idx == 0 else f"备{idx}"
                think = f"  [{entry.thinking}]" if kind == MODEL_KIND_CHAT else ""
                items.append(picker.Item(("entry", idx), f"[{tag}] {entry.display}{think}"))
        items.append(picker.Item(None, "操作", header=True))
        items.append(picker.Item(("add", None), "＋ 添加模型"))
        if entries:
            items.append(picker.Item(("clear", None), "清空此表"))

        picked = _menu(
            state,
            f"管理清单表：{table_name}（{kind}）",
            items,
            subtitle="Enter 选择 · Esc 返回",
        )
        if picked in (picker.BACK, picker.ABORT):
            return
        action, payload = picked

        if action == "add":
            candidates = state.catalog.refs(kind=kind)
            if not candidates:
                print(f"当前没有可用的 {kind} 模型，请先运行 /provide 接入。")
                continue
            ref_pick = _menu(
                state,
                f"向 {table_name} 添加 {kind} 模型",
                [picker.Item(ref, ref.display,
                             description=_score_suffix(state, ref.provider, ref.model_id))
                 for ref in candidates],
                subtitle="Enter 选择 · 输入筛选 · Esc 返回",
            )
            if ref_pick in (picker.BACK, picker.ABORT):
                continue
            thinking = THINKING_DEFAULT
            if kind == MODEL_KIND_CHAT:
                picked_thinking = _ask_thinking(state, ref_pick.provider, ref_pick.model_id)
                if picked_thinking is None:
                    continue
                thinking = picked_thinking
            new_entries = [*entries, TableEntry(ref_pick.provider, ref_pick.model_id, thinking)]
            try:
                result = state.apply_governance(gov.with_table(table_name, new_entries))
                _print_apply_feedback(result)
            except Exception as exc:
                print(f"{GLYPH['fail']} 保存失败（配置未改动）：{sanitize(str(exc))}")
            continue

        if action == "clear":
            try:
                result = state.apply_governance(gov.with_table(table_name, ()))
                _print_apply_feedback(result)
            except Exception as exc:
                print(f"{GLYPH['fail']} 清空失败（配置未改动）：{sanitize(str(exc))}")
            continue

        if action == "entry":
            idx = int(payload)
            entry = entries[idx]
            ops = []
            if idx > 0:
                ops.append(picker.Item("top", "设为默认（移到首位）"))
                ops.append(picker.Item("up", "上移一位"))
            if idx < len(entries) - 1:
                ops.append(picker.Item("down", "下移一位"))
            if kind == MODEL_KIND_CHAT:
                ops.append(picker.Item("thinking", f"修改思考强度（当前：{entry.thinking}）"))
            ops.append(picker.Item("delete", "移出此表"))
            op = _menu(state, f"编辑 {entry.display}", ops, subtitle="Enter 选择 · Esc 返回")
            if op in (picker.BACK, picker.ABORT):
                continue
            new_entries = list(entries)
            if op == "top":
                item = new_entries.pop(idx)
                new_entries.insert(0, item)
            elif op == "up":
                new_entries[idx - 1], new_entries[idx] = new_entries[idx], new_entries[idx - 1]
            elif op == "down":
                new_entries[idx + 1], new_entries[idx] = new_entries[idx], new_entries[idx + 1]
            elif op == "thinking":
                picked_thinking = _ask_thinking(state, entry.provider, entry.model_id, default=entry.thinking)
                if picked_thinking is None:
                    continue
                new_entries[idx] = TableEntry(entry.provider, entry.model_id, picked_thinking)
            elif op == "delete":
                new_entries.pop(idx)
            try:
                result = state.apply_governance(gov.with_table(table_name, new_entries))
                _print_apply_feedback(result)
            except Exception as exc:
                print(f"{GLYPH['fail']} 保存失败（配置未改动）：{sanitize(str(exc))}")


def _model_list_command(state: AppState, arg: str) -> None:
    if arg == "show":
        _show_tables(state)
        return
    if arg in TABLE_NAMES:
        _edit_single_table(state, arg)
        return
    if arg:
        print("用法：/model list [show | fast | default | deep | embedding]")
        return
    while True:
        gov = state.settings.governance()
        items = [picker.Item(None, "chat 档位表", header=True)]
        for name in CHAT_TABLES:
            items.append(picker.Item(name, f"{name:<10} {_format_table_summary(state, name, gov)}"))
        items.append(picker.Item(None, "embedding 表（重启生效，不跨模型 fallback）", header=True))
        for name in EMBED_TABLES:
            items.append(picker.Item(name, f"{name:<10} {_format_table_summary(state, name, gov)}"))
        picked = _menu(state, "模型清单表（第 2 层）", items, subtitle="Enter 编辑 · Esc 返回")
        if picked in (picker.BACK, picker.ABORT):
            return
        _edit_single_table(state, str(picked))


def _format_role_binding(state: AppState, role_id: str, gov: ModelGovernance) -> str:
    binding = gov.role(role_id)
    if binding.table is not None:
        raw_desc = f"表:{binding.table}"
    else:
        assert binding.direct is not None
        think = f"[{binding.direct.thinking}]" if binding.direct.thinking != THINKING_DEFAULT else ""
        raw_desc = f"直绑:{binding.direct.display}{think}"
    try:
        resolved = resolve_role(role_id, gov, state.catalog, state.secret_default_ref())
        target_desc = f"→ {resolved.primary.display}"
        if resolved.fallbacks:
            target_desc += f" (+{len(resolved.fallbacks)} 备选)"
    except ModelTargetUnavailableError:
        target_desc = "→ 未配置"
    extra = ""
    if role_id == ROLE_MEMORY_EMBED and str(state.settings.get("memory.source")).startswith("external:"):
        extra = "（外置插件若配 local/api 则以插件优先）"
    return f"{raw_desc}  {target_desc}{extra}"


def _show_roles(state: AppState) -> None:
    gov = state.settings.governance()
    print("模型角色绑定（第 3 层）")
    for heading, specs in roles_by_group():
        print(f"\n  [{heading}]")
        for spec in specs:
            print(f"    {spec.id:<16} {spec.label:<10} {_format_role_binding(state, spec.id, gov)}")


def _edit_single_role(state: AppState, role_id: str) -> None:
    spec = ROLE_BY_ID[role_id]
    gov = state.settings.governance()
    allowed_tables = table_names_for_kind(spec.kind)
    items = [picker.Item(None, f"绑定 {spec.kind} 档位表", header=True)]
    for tname in allowed_tables:
        items.append(picker.Item(("table", tname), f"表 {tname:<10} {_format_table_summary(state, tname, gov)}"))
    refs = state.catalog.refs(kind=spec.kind)
    if refs:
        items.append(picker.Item(None, f"直绑具体 {spec.kind} 模型（无表内 fallback）", header=True))
        for ref in refs:
            items.append(picker.Item(("direct", ref), ref.display,
                                     description=_score_suffix(state, ref.provider, ref.model_id)))

    picked = _menu(
        state,
        f"角色绑定：{spec.id}（{spec.label} · {spec.kind}）",
        items,
        subtitle="Enter 选择 · 输入筛选 · Esc 返回",
    )
    if picked in (picker.BACK, picker.ABORT):
        return
    mode, payload = picked
    if mode == "table":
        tname = str(payload)
        if tname == "deep":
            try:
                resolve_table("deep", gov, state.catalog, state.secret_default_ref())
            except ModelTargetUnavailableError as exc:
                print(f"{GLYPH['fail']} {exc}")
                return
        new_gov = gov.with_role(role_id, RoleBinding.for_table(tname))
    else:
        ref = payload
        thinking = THINKING_DEFAULT
        if spec.kind == MODEL_KIND_CHAT:
            picked_thinking = _ask_thinking(state, ref.provider, ref.model_id)
            if picked_thinking is None:
                return
            thinking = picked_thinking
        new_gov = gov.with_role(role_id, RoleBinding.for_entry(TableEntry(ref.provider, ref.model_id, thinking)))
    try:
        result = state.apply_governance(new_gov)
        _print_apply_feedback(result)
    except Exception as exc:
        print(f"{GLYPH['fail']} 保存失败（配置未改动）：{sanitize(str(exc))}")


def _model_roles_command(state: AppState, arg: str) -> None:
    if arg == "show":
        _show_roles(state)
        return
    if arg in ROLE_BY_ID:
        _edit_single_role(state, arg)
        return
    if arg:
        print("用法：/model roles [show | main | subagent | memory | tiny | knowledge_embed | memory_embed]")
        return
    while True:
        gov = state.settings.governance()
        items = []
        for heading, specs in roles_by_group():
            items.append(picker.Item(None, heading, header=True))
            for spec in specs:
                items.append(
                    picker.Item(spec.id, f"{spec.id:<16} {spec.label:<10} {_format_role_binding(state, spec.id, gov)}")
                )
        picked = _menu(state, "模型角色绑定（第 3 层）", items, subtitle="Enter 修改绑定 · Esc 返回")
        if picked in (picker.BACK, picker.ABORT):
            return
        _edit_single_role(state, str(picked))


def _switch_main_interactive(state: AppState) -> None:
    gov = state.settings.governance()
    scope = state.scope()
    items = [picker.Item(None, "档位表（含跨渠道容灾链）", header=True)]
    for tname in CHAT_TABLES:
        items.append(picker.Item(f"{_TABLE_PREFIX}{tname}", f"{tname:<10} {_format_table_summary(state, tname, gov)}"))
    if scope:
        items.append(picker.Item(None, "具体模型（选后设置思考强度，持久更新主对话）", header=True))
        for ref in scope:
            items.append(picker.Item(ref.display, ref.display,
                                     description=_score_suffix(state, ref.provider, ref.model_id)))
    items.append(picker.Item(None, "模型治理", header=True))
    items.append(picker.Item(_PICK_MANAGE_LIST, "管理清单表（/model list）"))
    items.append(picker.Item(_PICK_MANAGE_ROLES, "管理角色绑定（/model roles）"))

    binding = gov.role(ROLE_MAIN)
    default_key = (
        f"{_TABLE_PREFIX}{binding.table}"
        if binding.table is not None
        else (state.model_ref.display if state.model_ref in scope else None)
    )

    while True:
        picked = _menu(
            state,
            "选择主对话模型或档位表（跨会话持久生效）",
            items,
            default=default_key,
            subtitle="Enter 选择 · 输入筛选 · Esc 取消",
        )
        if picked in (picker.BACK, picker.ABORT):
            return
        if picked == _PICK_MANAGE_LIST:
            _model_list_command(state, "")
            return
        if picked == _PICK_MANAGE_ROLES:
            _model_roles_command(state, "")
            return
        if isinstance(picked, str) and picked.startswith(_TABLE_PREFIX):
            tname = picked.removeprefix(_TABLE_PREFIX)
            try:
                target = state.set_model_table(tname, persist=True)
            except ModelTargetUnavailableError as exc:
                print(f"{GLYPH['fail']} {exc}")
                return
            except Exception as exc:
                print(f"{GLYPH['fail']} 切换失败：{sanitize(str(exc))}")
                return
            think = f"（{target.primary.thinking}）" if target.primary.thinking != THINKING_DEFAULT else ""
            fb = f"  +{len(target.fallbacks)} 备选" if target.fallbacks else ""
            print(f"{GLYPH['ok']} Model: {tname} → {target.primary.display}{think}{fb}")
            return
        # 具体模型：进入第二步选思考强度，Esc 回到模型列表
        resolved = state.catalog.resolve(str(picked), scope, kind=MODEL_KIND_CHAT)
        if not isinstance(resolved, Resolved):
            print(f"没有匹配的可切换模型：{picked}")
            return
        thinking = _ask_thinking(state, resolved.ref.provider, resolved.ref.model_id)
        if thinking is None:
            continue
        try:
            target = state.set_model(resolved.ref.provider, resolved.ref.model_id, persist=True, thinking=thinking)
        except Exception as exc:
            print(f"{GLYPH['fail']} 切换失败：{sanitize(str(exc))}")
            return
        think_suffix = f"（{target.primary.thinking}）" if target.primary.thinking != THINKING_DEFAULT else ""
        print(f"{GLYPH['ok']} Model: {target.primary.display}{think_suffix}")
        return


def _model_command(state: AppState, argument: str) -> None:
    """`/model` 命令族统一入口。"""
    arg = (argument or "").strip()
    if not arg:
        _switch_main_interactive(state)
        return

    parts = arg.split(None, 1)
    head = parts[0].lower()
    tail = parts[1].strip() if len(parts) > 1 else ""

    if head == "list":
        _model_list_command(state, tail)
        return
    if head == "roles":
        _model_roles_command(state, tail)
        return
    if head == "info":
        _show_capabilities(state)
        return
    if head == "refresh":
        _refresh_capabilities(state)
        return

    if head in CHAT_TABLES and not tail:
        try:
            target = state.set_model_table(head, persist=True)
        except ModelTargetUnavailableError as exc:
            print(f"{GLYPH['fail']} {exc}")
            return
        except Exception as exc:
            print(f"{GLYPH['fail']} 切换失败：{sanitize(str(exc))}")
            return
        think = f"（{target.primary.thinking}）" if target.primary.thinking != THINKING_DEFAULT else ""
        fb = f"  +{len(target.fallbacks)} 备选" if target.fallbacks else ""
        print(f"{GLYPH['ok']} Model: {head} → {target.primary.display}{think}{fb}")
        return

    scope = state.scope()
    if not scope:
        print("没有可切换的 chat 模型：检查 secret.yaml 的 providers 与 enabled_models。")
        return

    if head in ("next", "prev") and not tail:
        target_ref = state.cycle_model(1 if head == "next" else -1)
        if target_ref is None:
            print("可切换的模型不足两个。")
            return
        state.set_model(target_ref.provider, target_ref.model_id, persist=True)
        print(f"{GLYPH['ok']} Model: {target_ref.display}")
        return

    # 具体模型切换：支持 `/model <ref>` 或 `/model <ref> <thinking>`
    ref_text = parts[0]
    thinking = THINKING_DEFAULT
    if tail:
        if tail in THINKING_LEVELS:
            thinking = tail
        else:
            ref_text = arg
    result = state.catalog.resolve(ref_text, scope, kind=MODEL_KIND_CHAT)
    if isinstance(result, Ambiguous):
        print(f"多个渠道都有 {ref_text}，请加渠道前缀：")
        for ref in result.candidates:
            print(f"  {ref.display}")
        return
    if isinstance(result, NotFound):
        if isinstance(state.catalog.resolve(ref_text, kind=MODEL_KIND_CHAT), Resolved):
            print(f"{ref_text} 不在可切换范围：检查 enabled_models。")
        else:
            print(f"没有匹配的可切换 chat 模型：{ref_text}")
        return
    try:
        target = state.set_model(result.ref.provider, result.ref.model_id, persist=True, thinking=thinking)
    except Exception as exc:
        print(f"{GLYPH['fail']} 切换失败：{sanitize(str(exc))}")
        return
    think_suffix = f"（{target.primary.thinking}）" if target.primary.thinking != THINKING_DEFAULT else ""
    print(f"{GLYPH['ok']} Model: {target.primary.display}{think_suffix}")
