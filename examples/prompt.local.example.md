<!-- 个人约定示例：复制到 ~/.config/tg-claude/prompt.local.md 按需改写；运行时追加在调度规则末尾。 -->
- 开头 `dsh:` → 用 `--model sonnet` 开一个管理会话，说明里写明：经 MCP `<你的 dsh MCP 服务名>` 派给 dsh 执行，`dsh_send` 用 wait=false、后台等哨兵文件（最长 35 分钟，超时发 TG），自己验收、压缩结果后回复 TG。
- 派给执行会话的说明里加上：照用户的 CLAUDE.md 规约做（语言、worktree、确认再做不可逆操作等）。
