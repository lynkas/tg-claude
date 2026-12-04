# tg-claude

在 Telegram 群里给 Claude Code 派活：一个常驻轮询进程收消息，交给一个「调度会话」分派到后台 Claude 会话（`claude --bg`），每个任务一个论坛话题，带看板、权限按钮、页脚、语音转写、自动收尾和看门狗。只用 Python 标准库（兼容 macOS 自带的 Python 3.9）。

> ⚠️ **安全**：所有 Claude 会话都以 `bypassPermissions`（免确认）运行。`allowed_users` 里的人在群里发一句话，就能以你的身份在这台机器上执行任意命令。白名单只放你自己，bot token 不要泄露。

> 状态：从一套在用的私有部署抽出来，日常在用。目前只支持 macOS（launchd）；依赖 Claude Code 的一些未公开细节，测过的版本是 2.1.336。

## 安装

让你的 AI 助手（如 Claude Code）读 [`INSTALL.md`](INSTALL.md) 照做就行；人也可以照着做。大致步骤：

```sh
git clone https://github.com/lynkas/tg-claude.git ~/tools/tg-claude-app && cd ~/tools/tg-claude-app
bin/tgc token                                  # 本人粘贴 bot token（不回显）
bin/tgc ids                                    # 查群 id、用户 id
bin/tgc init --chat <群id> --user <你的id>     # 写配置
bin/tgc doctor                                 # 体检，每项 ✅/⚠️/❌ 附修法
bin/tgc skill install && bin/tgc service install
```

## 目录

| 路径 | 作用 |
|---|---|
| `bin/tgc`、`src/tgc.py` | 安装与体检：`init`、`token`、`ids`、`doctor`、`service install/uninstall/status`、`skill install` |
| `src/tgconf.py` | 配置：读 `~/.config/tg-claude/config.json`（或 `TG_CLAUDE_CONFIG`），所有路径、群、用户、开关都从这里来 |
| `src/poll.py` | 主程序：getUpdates 长轮询、过滤、入队、调度、附件下载与语音转写 |
| `src/board.py` | 看板、`/tasks` 按钮、话题、送达、自动收尾、上下文闸门 |
| `src/footer.py` | 页脚（任务+结论只留最新一份在底部）、看板话题清理 |
| `src/tg-run.py` | 启动/续接 TG 会话，按会话挂 hooks（不改全局 settings） |
| `src/tg-hook.py` | hooks 本体：权限请求变按钮、回合结束抄送、出错提示 |
| `src/watchdog.py` | 看门狗：心跳过期或队列卡住时重启服务 |
| `src/trust.py` | 预信任目录（写 `~/.claude.json` 的 `hasTrustDialogAccepted`） |
| `src/send.py` | 发消息（Markdown 子集 → Telegram HTML、分段、页脚、话题） |
| `templates/listener-prompt.md` | 调度会话的规则模板（`{{CODE}}`、`{{STATE}}`、`{{SEND}}`、`{{CHAT}}` 等占位符） |
| `templates/SKILL.md` | Claude Code skill `tg-send` 的模板 |
| `examples/` | 配置、密钥、个人约定的示例 |
| `tests/` | 假 Telegram 服务器、假 `claude`、离线端到端测试、隐私扫描 |

代码和运行状态分开：状态（`tasks.json`、`routes.jsonl`、`sessions/`、日志、锁）都在配置的 `state_dir`。

## 手动配置（不用 tgc 时）

1. `mkdir -p ~/.config/tg-claude && chmod 700 ~/.config/tg-claude`
2. `cp examples/config.example.json ~/.config/tg-claude/config.json`，填 `dispatch_chats`（群 id）、`allowed_users`（你的用户 id）、`claude.bin`、时区、工作目录。
3. `cp examples/secrets.env.example ~/.config/tg-claude/secrets.env && chmod 600 ~/.config/tg-claude/secrets.env`，填 bot token。**不要提交到 git。**
4. 可选：`examples/prompt.local.example.md` → `~/.config/tg-claude/prompt.local.md`，写你自己的派活约定，会追加在调度规则后面。
5. `python3 src/tgconf.py --show` 查看生效配置（不含密钥）。

Telegram 侧：群开启话题；bot 设为管理员，给「管理话题、置顶、删除消息」权限（bot 是管理员就能收到群里所有消息；不当管理员则要在 BotFather 关掉 privacy mode）。

`claude.launch_via`：一般用 `direct`；macOS 上 launchd 启动的进程直接跑 `claude` 会因 TCC 卡住时，改 `ssh`（经 ssh 回本机执行，需要配 `ssh_key`、`ssh_target`）。

## 运行

```
python3 src/poll.py --daemon     # 常驻（交给 launchd/systemd，KeepAlive）
python3 src/poll.py --status     # 看 offset 和队列
python3 src/watchdog.py          # 每 5 分钟跑一次
```

## 测试

```
tests/run_offline.sh     # 假 Telegram + 假 claude + 临时状态目录，最后一行 PASS/FAIL
tests/run_install.sh     # 假 HOME 里从零跑一遍 tgc init/token/ids/doctor/service/skill
tests/privacy_scan.sh    # 仓库里不能有 token、真实 id、个人路径、邮箱
```

`TG_DRY=1`（Telegram 调用只写 `state_dir/dry.log`）+ `TG_AGENTS_JSON=<文件>`（代替 `claude agents --json`）可以在状态副本上试跑 `board.py`。

## 对 Claude Code 的依赖

用到：`claude --bg`、`--resume`（会分叉出新 session id）、`agents --json --all`、`stop`、`-p … --append-system-prompt-file --output-format json`，hooks `PermissionRequest`/`Stop`/`StopFailure`/`Notification`，以及**未公开的内部格式**：`~/.claude/projects/*/<sid>.jsonl`（分叉记录、用量）、`~/.claude.json` 的目录信任字段。Claude Code 升级后先跑测试；这些调用计划集中到一个兼容层。

## 路线

- [x] P1 配置外置、去硬编码、离线测试
- [x] P1.5 已有部署切到本仓库（状态目录不变，只换代码路径）
- [x] P2 `tgc` 安装与体检、launchd 单元生成、给 AI 看的 `INSTALL.md`
- [ ] `tgc export`/`import`（换机器搬状态）、systemd
- [ ] P3 claude CLI 兼容层 + 更多单测
- [ ] P4 文档、i18n
