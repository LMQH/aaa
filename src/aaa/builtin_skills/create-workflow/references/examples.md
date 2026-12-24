# Workflow 范例

需要完整可套用的定义样例时阅读。

## 范例 1：测试失败才修 + 复测

```json
{
  "name": "test_fix_verify",
  "description": "先跑单测；失败才调用私有 fixer 修复并复测",
  "actors": {
    "fixer": {
      "kind": "agent",
      "description": "根据失败日志定位并最小化修复代码",
      "model": "default",
      "tools": ["read_file", "edit_file", "grep", "find"],
      "instructions": "你收到的是上一步测试失败的完整输出。先读相关源码与测试，做最小修复，不要改动无关文件；完成后简述修改原因。"
    }
  },
  "steps": [
    { "kind": "command", "name": "initial_test", "command": "pytest -q", "sandbox_mode": "read-only" },
    {
      "kind": "condition",
      "name": "if_test_failed",
      "after": "initial_test",
      "status": "failed",
      "then": [
        { "kind": "agent", "name": "repair", "ref": "fixer" },
        { "kind": "command", "name": "retest", "command": "pytest -q", "fail_fast": true, "sandbox_mode": "read-only" }
      ]
    }
  ]
}
```

## 范例 2：带私有随包脚本 `scripts` 的跨仓库复用流水线

```json
{
  "name": "summarize_errors",
  "description": "用私有脚本过滤错误行并交给分析 Agent 总结",
  "sandbox_mode": "read-only",
  "actors": {
    "analyst": {
      "kind": "agent",
      "model": "fast",
      "instructions": "基于上一步提取出的错误摘要，给出按优先级排序的排查建议。"
    }
  },
  "scripts": {
    "filter_err.py": "import sys\nlines = [l for l in sys.stdin if 'ERROR' in l or 'FAILED' in l]\nprint(''.join(lines[-50:]) or 'NO_ERRORS')\n"
  },
  "steps": [
    { "kind": "command", "name": "filter", "script": "filter_err.py", "stdin": "input" },
    {
      "kind": "condition",
      "name": "has_errors",
      "after": "filter",
      "contains": "ERROR",
      "then": [
        { "kind": "agent", "name": "analyze", "ref": "analyst" }
      ]
    }
  ]
}
```

## 范例 3：Router 路由 + Loop 重试

```json
{
  "name": "route_and_retry",
  "steps": [
    { "kind": "command", "name": "classify", "command": "echo BUG" },
    {
      "kind": "router", "name": "dispatch", "after": "classify",
      "routes": [
        { "name": "bug_branch", "when": { "contains": "BUG" }, "steps": [
          { "kind": "command", "name": "fix", "command": "echo FIXED" }
        ]},
        { "name": "doc_branch", "when": { "contains": "DOC" }, "steps": [
          { "kind": "command", "name": "doc", "command": "echo DOC" }
        ]}
      ],
      "else": [
        { "kind": "command", "name": "fallback", "command": "echo OTHER" }
      ]
    },
    {
      "kind": "loop", "name": "retry", "max_iterations": 3,
      "end_condition": { "contains": "DONE" },
      "steps": [
        { "kind": "command", "name": "probe", "command": "echo DONE" }
      ]
    }
  ]
}
```

## 范例 4：交互式前台步骤确认

```json
{
  "name": "release_check",
  "steps": [
    {
      "kind": "command", "name": "publish", "command": "echo publish",
      "human_review": {
        "requires_confirmation": true,
        "confirmation_message": "确认发布检查步骤？",
        "on_reject": "skip"
      }
    },
    { "kind": "command", "name": "report", "command": "echo reported" }
  ]
}
```

仅在交互式 `/workflow run release_check` 前台运行；后台 `run_workflow` / `delegate_task workflow:release_check` 会在启动前拒绝。
