文件与检索工具会拒绝被排除的路径（环境与密钥文件、私钥、凭据目录、依赖与构建目录等），返回 `Error: …`；`read-only` 下还拒绝启动目录之外的路径。`find` 与 `grep` 遵守同一套排除规则。

- `read_file`：读文件，输出带行号。文件过大时用 `start_line` / `end_line` 分段读，或先用 `grep` 定位再读对应的行段。
- `list_files`：列目录；`recursive=true` 按目录树列出，`pattern` 按文件名过滤。
- `grep`：找内容，按正则检索，默认从启动 aaa 的目录搜起；用 `path` 和 `include` 收窄范围。
- `find`：按 glob 模式找文件，如 `**/*.json`；用 `path` 收窄搜索目录。
- `write_file`：新建文件或整体重写，父目录自动创建。
- `edit_file`：修改已有文件。先读原文；`old_str` 取原文的精确片段，不带行号，也不要凭记忆写。它必须只命中一处，命中多处时补上下文，确实要全部替换才用 `replace_all`。
- `move_file`：移动或重命名单个文件，目标已存在时默认拒绝。
- `delete_file`：只删文件，不删目录。
