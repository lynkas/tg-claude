# 安装 tg-claude

这份说明写给**帮用户安装的 AI 助手**（Claude Code 等），人也可以照着做。按顺序执行，每步做完跑「验证」，通过再往下。

标 **🛑 本人** 的步骤只能由用户本人完成：停下来，把要做的事一步步告诉用户，等用户确认做完再继续。**不要替用户做，也不要替用户点头。**

## 0. 🛑 先让用户确认安全风险

把下面这段原样给用户看，得到明确同意（比如回复「我同意」）后才继续：

> tg-claude 让你在 Telegram 群里给这台电脑上的 Claude Code 派活。所有会话都以 `bypassPermissions`（免确认）运行：白名单里的人在群里发一句话，Claude 就能以你的身份在这台电脑上读写文件、执行任意命令、联网。安全只靠两点：白名单里只有你自己，bot token 不泄露。如果群被别人控制、或 token 外泄，等于把电脑交给了别人。

用户不同意就停止安装。

## 1. 检查环境

- macOS（服务管理用 launchd；Linux 能跑，但 `tgc service` 不支持，要自己写 systemd 单元）
- Python 3.9+：macOS 自带的 `/usr/bin/python3` 就行，**服务也用它跑**
- Claude Code 已安装并登录：`claude --version` 能出版本号，且用户在终端里跑过 `claude`、完成登录
- 可选：语音转文字需要 whisper.cpp（`whisper-cli` + 模型）和 `ffmpeg`

## 2. 放代码

代码要放在用户主目录下。macOS 上 launchd 启动的服务读不到 `/Volumes/...` 里的东西，`~/` 下面若有软链接指向外接盘也一样。

```sh
git clone https://github.com/lynkas/tg-claude.git ~/tools/tg-claude-app
cd ~/tools/tg-claude-app
bin/tgc --help
```

后面的命令都在这个目录里执行。

## 3. 🛑 本人：建 bot、建群

告诉用户在 Telegram 里做：

1. 找 @BotFather → `/newbot` → 起名，拿到 token（形如 `123456:ABC...`）。**token 不要发给 AI，也不要贴到聊天里。**
2. 新建一个群，把 bot 拉进来。
3. 群设置里打开「话题」（Topics）。打开后群会变成超级群，id 以 `-100` 开头。
4. 把 bot 设为管理员，至少勾选：管理话题、删除消息、置顶消息。bot 当了管理员就能收到群里所有消息，privacy mode 不用关。
5. 在群里随便发一句话（后面查 id 要用）。

## 4. 🛑 本人：写入 token

让用户**自己在终端里**运行下面的命令，在提示处粘贴 token。输入不显示，写入的文件权限是 600。

```sh
cd ~/tools/tg-claude-app && bin/tgc token
```

在 Claude Code 里，可以让用户在输入框键入 `! cd ~/tools/tg-claude-app && bin/tgc token`。AI 不要自己读、打印或复述 token。

> 还没有配置文件时，token 会写到默认位置 `~/.config/tg-claude/secrets.env`，后面 `init` 也用这个位置。

## 5. 查 id、写配置

```sh
bin/tgc ids
```

输出里有群 id（`-100...`，标着「话题已开」）和发过消息的用户 id。**和用户核对**哪个是他本人，`--user` 只填他自己。

```sh
bin/tgc init --chat <群id> --user <用户本人的id>
# 可选参数：--cwd ~/tg-work（新任务默认工作目录）  --trust-root ~/projects（允许 Claude 预信任的项目根目录）
#           --tz Asia/Shanghai  --label tg-claude  --claude /path/to/claude
```

配置写在 `~/.config/tg-claude/config.json`，字段说明见 `examples/config.example.json`。想加个人的派活约定，参照 `examples/prompt.local.example.md` 写 `~/.config/tg-claude/prompt.local.md`。

## 6. 体检

```sh
bin/tgc doctor
```

要求没有 ❌（退出码 0）。每个 ❌ 下面都写了修法。属于 🛑 本人的（BotFather、群设置、系统设置）就交给用户去做，做完再跑一遍。⚠️ 可以先不管，但要告诉用户。

## 7. 装服务和技能

```sh
bin/tgc skill install      # 让派出去的 Claude 会话能回 Telegram（~/.claude/skills/tg-send）
bin/tgc service install    # launchd：主服务 + 每 5 分钟一次的看门狗
bin/tgc service status
```

`tgc` 不会覆盖不是它自己装的 plist 或技能文件，会直接报错退出。遇到这种情况先问用户，用户同意了才加 `--force`；加了也会先备份。

## 8. 端到端验证

1. 让用户在群里发：「你好，回我一句当前时间」。
2. 1–2 分钟内应该收到回复。看日志：`tail -f ~/.local/state/tg-claude/poll.log`（`state_dir` 改过的话看改后的目录）。
3. 再让用户发一个小任务，比如「在 ~/tg-work 里建个 hello.txt」。应该会开一个新话题，任务在里面汇报。

### macOS：日志显示调度超时、`claude` 卡住

launchd 启动的进程直接跑 `claude`，可能被 macOS 隐私保护（TCC）卡住。改成经 ssh 回本机执行：

1. 🛑 本人：系统设置 → 通用 → 共享 → 打开「远程登录」。
2. 生成专用密钥，并把公钥加进 `authorized_keys`：
   ```sh
   ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519_tgc
   cat ~/.ssh/id_ed25519_tgc.pub >> ~/.ssh/authorized_keys
   ssh -i ~/.ssh/id_ed25519_tgc -o IdentitiesOnly=yes $USER@localhost true   # 第一次连要接受主机指纹
   ```
3. 改配置的 `claude` 部分：`"launch_via": "ssh", "ssh_key": "~/.ssh/id_ed25519_tgc", "ssh_target": "<用户名>@localhost"`。
4. 跑 `bin/tgc doctor`，确认「claude（ssh）」是 ✅；再跑 `bin/tgc service install` 重启服务。

## 卸载

```sh
bin/tgc service uninstall   # 停服务，plist 改名备份
```

状态目录（`~/.local/state/tg-claude`）、配置目录（`~/.config/tg-claude`）、技能目录（`~/.claude/skills/tg-send`）要不要删，问用户。

## 给 AI 的约束

- 不打印、不复述、不提交 token；不往仓库里写任何配置或状态。
- 🛑 步骤不代做；用户没确认安全风险就不装。
- 别的部署的文件（同名 plist、已有的 `tg-send` 技能）不覆盖；确实要覆盖，先问用户。
- 命令可能卡住时加超时（macOS 没有 `timeout`：`perl -e 'alarm 60; exec @ARGV' <命令>`）。
