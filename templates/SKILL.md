---
name: tg-send
description: 把指定内容（文字、日志、报告、图片、文件）通过 tg-claude 配置的 Telegram bot 发到群里。用户说"发到 telegram / tg 通知我 / 推送到 tg"，或任务完成后要求用 Telegram 通知时使用。
---

# tg-send

- 目标群：默认是 tg-claude 配置的 env 文件里 `TG_CHAT_ID` 指的群；`TG_CHAT_ID=<id>` 环境变量可换群，`TG_THREAD_ID=<id>` 发到话题。
- 凭证：只读 tg-claude 配置 `telegram.env_file`（`TG_BOT_TOKEN`），不 source；**不要把 token 打印到输出、写进日志或提交到 git**。

## 用法

脚本：`{{SEND}}`（只用 Python 标准库）

```bash
S={{SEND}}
$S "**训练跑完了**，日志 `/path/train.log`"   # 默认转换 Markdown 子集（见下）
$S --plain "原样发，不转换"
some_cmd | $S --tag build              # stdin，正文前加 #build
$S --text-file /path/report.txt        # 文件内容当正文（超 4096 字符自动按行分段）
$S --html "<b>完成</b> 见 <a href='https://…'>报告</a>"
$S --file /path/train.log --caption "#train 日志"   # 作为文件发
$S --photo /path/shot.png --caption "截图"          # 作为图片发
$S --dry-run "测试"                    # 只看会怎么发，不真发
$S --reply-to 5745 "结论…"            # 作为对某条消息的回复发送，并给原消息打 👌
$S --reply-to 5745 --react 🤔 "问题…" # 提问时打 🤔；--react none 不打（只能用 Telegram 规定的 reaction emoji，没有 ✅）
```

**默认格式转换**：`` `行内代码` ``、```` ```代码块``` ````、`**粗体**`、`# 标题` 行（→粗体）、单独一行 `---`（→分隔线）会转成 Telegram HTML，其余原样（先转义 `& < >`；`#tag` 不算标题）。Telegram 报解析错误时自动改发纯文本，消息不丢；`--plain` 关闭转换。写法约定：代码、路径、文件名、命令用反引号；标题用粗体；内容简洁。从 Telegram 派来的会话（tg-claude）的消息结构：第一行「会话：名」→ 详细内容 → 分隔线（单独一行 `---`）→ `**任务**` 小标题下一句话概括任务 → `**结论**` 小标题下写结论。

其他选项：`--silent` 静默通知；`--notify` 强制响铃（tg-claude 新群默认静音，只有带 `**结论**` 小标题的才响；`--tag claude` 已废弃并被忽略）；`--preview` 打开链接预览（默认关）；`--markdown` 用 MarkdownV2（需自己转义特殊字符，一般优先 `--html` 或纯文本）。成功时每条消息打印一个 message_id；失败打印 Telegram 返回的错误并以非 0 退出。

## 注意

- 发出去就是发到群里，所有成员可见：含密钥、密码、私密数据的内容先问用户再发。
- 内容由用户指定；不确定发什么、发不发时先确认，不要自作主张群发。
- 长内容（大段日志）优先 `--file`，而不是刷屏分段。
- 自己写格式（`--html`/`--markdown`）的消息不自动分段，超长会报错；默认转换的消息会自动分段。
- 图片上限 10MB，文件上限 50MB（Bot API 限制）。

## 从 Telegram 指挥 Claude

群里发消息会被 tg-claude 的 poll.py 收下并派给 Claude 会话，见 tg-claude 仓库的 README。
