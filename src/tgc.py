#!/usr/bin/env python3
"""tgc：tg-claude 的安装与体检命令。只用标准库，兼容 Python 3.9。

  tgc init --chat <群id> --user <用户id> [...]   写配置文件（已存在则拒绝，--force 先备份再覆盖）
  tgc token                                     从标准输入读 bot token 写进 env 文件（chmod 600，不回显）
  tgc ids                                       读 bot 最近收到的消息，列出群 id、话题、用户 id（服务没在跑时用）
  tgc doctor [--offline]                        逐项检查安装前提，输出 ✅/⚠️/❌ 和修法；有 ❌ 时退出码 1
  tgc service install|uninstall|status [--print] [--no-load] [--force]   macOS launchd：主服务 + 看门狗
  tgc skill install [--force]                   安装 Claude Code 技能 tg-send（SKILL.md + send.py 软链接）

配置文件位置：环境变量 TG_CLAUDE_CONFIG，否则 ~/.config/tg-claude/config.json。
"""
import argparse
import getpass
import json
import os
import platform
import plistlib
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tgconf as CFG   # noqa: E402

TESTED_CLAUDE = "2.1.336"   # 最后一次完整验证过的 Claude Code 版本
IS_MAC = platform.system() == "Darwin"
LAUNCH_AGENTS = Path.home() / "Library" / "LaunchAgents"


# ---------- 小工具 ----------

def tg(method, timeout=20, **params):
    token = CFG.read_env().get("TG_BOT_TOKEN")
    if not token:
        raise RuntimeError("没有 bot token（先跑 tgc token）")
    data = urllib.parse.urlencode(params).encode() if params else None
    try:
        with urllib.request.urlopen(f"{CFG.API_BASE}/bot{token}/{method}", data=data, timeout=timeout) as r:
            j = json.loads(r.read())
    except urllib.error.HTTPError as e:   # Bot API 出错时也回 JSON
        j = json.loads(e.read() or b"{}")
    except Exception as e:
        raise RuntimeError(f"{method}: {type(e).__name__}: {str(e).replace(token, '<token>')}")
    if not j.get("ok"):
        raise RuntimeError(f"{method}: {j.get('description', j)}")
    return j["result"]


def backup(p):
    b = p.with_name(p.name + time.strftime(".bak-%Y%m%d-%H%M%S"))
    p.rename(b)
    return b


def write_private(p, text):
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(p, 0o600)


def run(cmd, timeout=30, **kw):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"超时 {timeout}s")
    except OSError as e:
        return subprocess.CompletedProcess(cmd, 127, "", str(e))


def label_loaded(label):
    if not IS_MAC:
        return None
    r = run(["/bin/launchctl", "print", f"gui/{os.getuid()}/{label}"], timeout=10)
    if r.returncode != 0:
        return None
    for line in r.stdout.splitlines():
        if line.strip().startswith("pid ="):
            return int(line.split("=")[1])
    return 0   # 已加载但没有进程


# ---------- init / token ----------

def detect_tz():
    try:
        p = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in p:
            return p.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return "UTC"


def detect_claude():
    for c in (shutil.which("claude"), str(Path.home() / ".local/bin/claude"), str(Path.home() / ".claude/local/claude")):
        if c and os.access(c, os.X_OK):
            return c.replace(str(Path.home()), "~", 1)
    return "claude"


def cmd_init(a):
    p = CFG.config_path()
    if p.exists() and not a.force:
        sys.exit(f"配置已存在：{p}（要重写加 --force，会先备份）")
    if p.exists():
        print(f"已备份旧配置 → {backup(p)}")
    cfg = {
        "general": {"timezone": a.tz or detect_tz(), "state_dir": a.state_dir, "default_cwd": a.cwd,
                    "trust_roots": a.trust_root or [], "service_label": a.label},
        "telegram": {"env_file": a.env_file, "dispatch_chats": [int(x) for x in a.chat],
                     "allowed_users": [int(x) for x in a.user], "legacy_listen": False, "board_topic": "📋 任务看板"},
        "claude": {"bin": a.claude or detect_claude(), "dispatch_model": "sonnet", "launch_via": a.launch_via},
        "media": {"whisper": "", "ffmpeg": "ffmpeg", "whisper_model": "", "whisper_lang": "zh"},
        "prompt": {"local_file": "~/.config/tg-claude/prompt.local.md"},
    }
    if a.launch_via == "ssh":
        cfg["claude"].update(ssh_key=a.ssh_key, ssh_target=a.ssh_target or "")
    write_private(p, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    Path(os.path.expanduser(a.cwd)).mkdir(parents=True, exist_ok=True)
    print(f"已写配置：{p}\n下一步：tgc token（本人在终端输入 bot token），然后 tgc doctor")


def cmd_token(a):
    env = CFG.ENV_FILE
    tok = getpass.getpass("粘贴 bot token（不显示）：") if sys.stdin.isatty() else sys.stdin.readline()
    tok = tok.strip()
    if ":" not in tok or len(tok) < 30:
        sys.exit("看起来不像 bot token（格式 123456:ABC…），没写入")
    lines = [ln for ln in (env.read_text().splitlines() if env.exists() else []) if not ln.startswith("TG_BOT_TOKEN=")]
    if not any(ln.startswith("TG_CHAT_ID=") for ln in lines) and CFG.MAIN_CHAT:
        lines.append(f"TG_CHAT_ID={CFG.MAIN_CHAT}")
    write_private(env, "\n".join([f"TG_BOT_TOKEN={tok}"] + lines) + "\n")
    print(f"已写入 {env}（权限 600）。token 不会再显示；下一步 tgc doctor")


# ---------- ids ----------

def cmd_ids(a):
    if label_loaded(CFG.SERVICE_LABEL) and not a.force:
        sys.exit("服务正在跑，会和它抢消息；先 tgc service uninstall，或加 --force")
    ups = tg("getUpdates", limit=100)
    chats, users = {}, {}
    for u in ups:
        m = u.get("message") or u.get("edited_message") or u.get("channel_post") or {}
        c, f = m.get("chat") or {}, m.get("from") or {}
        if c:
            e = chats.setdefault(c["id"], {"title": c.get("title") or c.get("username") or "", "type": c.get("type"),
                                           "forum": c.get("is_forum", False), "threads": set()})
            if m.get("message_thread_id"):
                e["threads"].add(m["message_thread_id"])
        if f and not f.get("is_bot"):
            users[f["id"]] = f.get("username") or f.get("first_name") or ""
    if not ups:
        print("bot 最近没收到消息。让本人在目标群里发一句话（privacy mode 要先关），再跑一次。")
        return
    print("群：")
    for cid, e in chats.items():
        print(f"  {cid}  {e['type']}{' 话题已开' if e['forum'] else ''}  「{e['title']}」"
              + (f"  话题 {sorted(e['threads'])}" if e["threads"] else ""))
    print("用户（发过消息的人）：")
    for uid, n in users.items():
        print(f"  {uid}  {n}")
    print("填进 tgc init --chat <群id> --user <你的用户id>（只填你自己的）")


# ---------- doctor ----------

class Report:
    def __init__(self):
        self.bad = 0

    def ok(self, name, detail=""):
        print(f"✅ {name}" + (f" — {detail}" if detail else ""))

    def warn(self, name, detail="", fix=""):
        print(f"⚠️  {name}" + (f" — {detail}" if detail else "") + (f"\n     修法：{fix}" if fix else ""))

    def fail(self, name, detail="", fix=""):
        self.bad += 1
        print(f"❌ {name}" + (f" — {detail}" if detail else "") + (f"\n     修法：{fix}" if fix else ""))


def ver_tuple(s):
    out = []
    for x in s.split("."):
        d = "".join(ch for ch in x if ch.isdigit())
        out.append(int(d) if d else 0)
    return tuple(out)


def cmd_doctor(a):
    R = Report()
    # Python 与配置
    if sys.version_info >= (3, 9):
        R.ok("Python", sys.version.split()[0])
    else:
        R.fail("Python", sys.version.split()[0], "需要 3.9 以上")
    cp = CFG.config_path()
    if cp.is_file():
        R.ok("配置文件", str(cp))
    else:
        R.fail("配置文件", f"{cp} 不存在", "tgc init --chat <群id> --user <用户id>")
    if CFG.DISPATCH_CHATS:
        R.ok("调度群", ", ".join(str(c) for c in sorted(CFG.DISPATCH_CHATS)))
    else:
        R.fail("调度群", "telegram.dispatch_chats 为空", "tgc ids 查群 id，写进配置")
    if CFG.ALLOWED_USERS:
        R.ok("允许的用户", ", ".join(str(u) for u in sorted(CFG.ALLOWED_USERS)))
    else:
        R.fail("允许的用户", "telegram.allowed_users 为空：谁的消息都不会处理", "tgc ids 查你自己的用户 id")

    # 密钥
    env = CFG.ENV_FILE
    conf = CFG.read_env()
    if not conf.get("TG_BOT_TOKEN"):
        R.fail("bot token", f"{env} 里没有 TG_BOT_TOKEN", "本人在终端跑 tgc token")
    else:
        mode = env.stat().st_mode & 0o777 if env.exists() else None
        if mode is not None and mode & 0o077:
            R.fail("bot token", f"{env} 权限 {oct(mode)}，别人可读", f"chmod 600 {env}")
        else:
            R.ok("bot token", f"在 {env}（不显示）")

    # Telegram
    if a.offline or not conf.get("TG_BOT_TOKEN"):
        R.warn("Telegram 检查", "跳过（--offline 或没有 token）")
    else:
        try:
            me = tg("getMe")
            R.ok("bot", "@" + me.get("username", "?"))
            wh = tg("getWebhookInfo")
            if wh.get("url"):
                R.fail("webhook", "bot 设了 webhook，getUpdates 收不到消息", "调 deleteWebhook，或换一个专用 bot")
            admin_all = bool(CFG.DISPATCH_CHATS)
            for chat in sorted(CFG.DISPATCH_CHATS):
                try:
                    c = tg("getChat", chat_id=chat)
                except Exception as e:
                    R.fail(f"群 {chat}", str(e)[:120], "确认 bot 在群里、id 正确（tgc ids）")
                    continue
                name = f"群 {chat}「{c.get('title', '')}」"
                if c.get("type") != "supergroup":
                    R.fail(name, f"类型 {c.get('type')}", "群设置里打开话题（会自动升级成超级群），再 tgc ids 取新 id")
                elif not c.get("is_forum"):
                    R.fail(name, "没开话题", "群设置 → Topics 打开")
                else:
                    R.ok(name, "超级群，话题已开")
                m = tg("getChatMember", chat_id=chat, user_id=me["id"])
                if m.get("status") != "administrator":
                    admin_all = False
                    R.fail(f"{name} bot 权限", f"bot 是 {m.get('status')}", "把 bot 设为管理员，勾选管理话题、删除消息、置顶消息")
                else:
                    miss = [n for k, n in (("can_manage_topics", "管理话题"), ("can_delete_messages", "删除消息"),
                                           ("can_pin_messages", "置顶消息")) if not m.get(k)]
                    if miss:
                        R.fail(f"{name} bot 权限", "缺：" + "、".join(miss), "群管理员设置里给 bot 勾上")
                    else:
                        R.ok(f"{name} bot 权限", "管理员，能管理话题、删除、置顶")
            # 群里不 @bot 的消息：privacy mode 关掉，或 bot 是管理员，二者有一个就能收到
            if me.get("can_read_all_group_messages"):
                R.ok("能收到群里所有消息", "privacy mode 已关")
            elif admin_all:
                R.ok("能收到群里所有消息", "bot 在调度群里是管理员（privacy mode 开着也不影响）")
            else:
                R.fail("收不到群里不 @bot 的消息", "privacy mode 开着，且 bot 不是管理员",
                       "BotFather → /mybots → 选 bot → Bot Settings → Group Privacy → Turn off，然后把 bot 移出群再拉回来；或把 bot 设为管理员")
        except Exception as e:
            R.fail("Telegram API", str(e)[:200], "检查网络和 token")

    # Claude Code
    cb = CFG.CLAUDE
    if "/" in cb and not os.access(cb, os.X_OK):
        R.fail("claude", f"{cb} 不存在或不可执行", "装 Claude Code，或改配置 claude.bin")
    elif "/" not in cb and not shutil.which(cb):
        R.fail("claude", f"PATH 里找不到 {cb}", "配置 claude.bin 写绝对路径（服务的 PATH 很短）")
    via = CFG.C["claude"]["launch_via"]
    r = run(CFG.SHELL + [f"{CFG.q(cb)} --version"], timeout=40)
    if r.returncode == 0:
        v = (r.stdout.strip().split() or ["?"])[0]
        R.ok(f"claude（{via}）", r.stdout.strip()[:60])
        if ver_tuple(v)[:2] != ver_tuple(TESTED_CLAUDE)[:2]:
            R.warn("Claude Code 版本", f"{v}，tg-claude 测过的是 {TESTED_CLAUDE}",
                   "用到了 --bg、agents --json、会话记录格式等内部细节；有问题先看 README「对 Claude Code 的依赖」")
    else:
        fix = "检查 claude.bin"
        if via == "ssh":
            fix = ("系统设置 → 通用 → 共享 → 打开「远程登录」；把 claude.ssh_key 对应的公钥加进 ~/.ssh/authorized_keys；"
                   "先手动 ssh 一次接受主机指纹")
        R.fail(f"claude（{via}）", (r.stderr or r.stdout).strip()[-200:], fix)

    # 路径
    code = str(CFG.CODE_DIR)
    if IS_MAC and code.startswith("/Volumes/"):
        R.warn("代码位置", f"{code} 在外接卷上", "launchd 启动的服务可能读不到（TCC）；用 git clone 放到 ~ 下面再装服务")
    else:
        R.ok("代码位置", code)
    try:
        CFG.STATE_DIR.mkdir(parents=True, exist_ok=True)
        t = CFG.STATE_DIR / ".doctor-write-test"
        t.write_text("x")
        t.unlink()
        R.ok("状态目录", str(CFG.STATE_DIR))
    except OSError as e:
        R.fail("状态目录", f"{CFG.STATE_DIR} 不可写：{e}")
    if CFG.DEFAULT_CWD.is_dir():
        R.ok("默认工作目录", str(CFG.DEFAULT_CWD))
    else:
        R.fail("默认工作目录", f"{CFG.DEFAULT_CWD} 不存在", f"mkdir -p {CFG.DEFAULT_CWD}")

    # 语音（可选）
    if CFG.WHISPER:
        if os.access(CFG.WHISPER, os.X_OK) and CFG.WHISPER_MODEL and CFG.WHISPER_MODEL.is_file() and shutil.which(CFG.FFMPEG):
            R.ok("语音转写", CFG.WHISPER)
        else:
            R.warn("语音转写", "whisper、模型或 ffmpeg 缺一样，语音消息不会转文字", "改 media 配置，或把 media.whisper 留空")
    else:
        R.ok("语音转写", "未启用（可选）")

    # 服务与技能
    if IS_MAC:
        pid = label_loaded(CFG.SERVICE_LABEL)
        if pid:
            R.ok("服务", f"{CFG.SERVICE_LABEL} 在跑，pid {pid}")
        elif pid == 0:
            R.warn("服务", f"{CFG.SERVICE_LABEL} 已加载但没有进程", f"看 {CFG.STATE_DIR}/launchd.log")
        else:
            R.warn("服务", "没装", "检查都通过后 tgc service install")
        if label_loaded(CFG.SERVICE_LABEL + "-watchdog") is None:
            R.warn("看门狗", "没装", "tgc service install 会一起装")
    else:
        R.warn("服务", "非 macOS：tgc service 只支持 launchd；可手动用 systemd --user 跑 poll.py --daemon")
    sk = Path.home() / ".claude/skills/tg-send/send.py"
    if sk.exists():
        R.ok("tg-send 技能", str(sk))
    else:
        R.warn("tg-send 技能", "没装：派出去的会话没法回 Telegram", "tgc skill install")

    print("\n⚠️  安全：所有会话都以 bypassPermissions 运行。allowed_users 里的人在群里发一句话，"
          "就能在这台机器上以你的身份执行任意命令。只把自己加进去，token 不要泄露。")
    print(f"\n{'有 ' + str(R.bad) + ' 项没通过' if R.bad else '全部通过'}")
    sys.exit(1 if R.bad else 0)


# ---------- service ----------

def plists():
    py = sys.executable
    env = {"TG_CLAUDE_CONFIG": str(CFG.config_path()),
           "PATH": f"{Path.home()}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
           "LANG": "en_US.UTF-8"}
    log = str(CFG.STATE_DIR / "launchd.log")
    main = {"Label": CFG.SERVICE_LABEL, "ProgramArguments": [py, str(CFG.CODE_DIR / "poll.py"), "--daemon"],
            "EnvironmentVariables": env, "KeepAlive": True, "RunAtLoad": True, "ThrottleInterval": 30,
            "StandardOutPath": log, "StandardErrorPath": log}
    wd = {"Label": CFG.SERVICE_LABEL + "-watchdog", "ProgramArguments": [py, str(CFG.CODE_DIR / "watchdog.py")],
          "EnvironmentVariables": env, "StartInterval": 300, "RunAtLoad": False,
          "StandardOutPath": log, "StandardErrorPath": log}
    return [(LAUNCH_AGENTS / f"{d['Label']}.plist", d) for d in (main, wd)]


def ours(path):
    try:
        d = plistlib.loads(path.read_bytes())
        return any(str(CFG.CODE_DIR) in x for x in d.get("ProgramArguments", []))
    except Exception:
        return False


def cmd_service(a):
    if not IS_MAC:
        sys.exit("tgc service 只支持 macOS launchd。Linux 可写 systemd --user 单元：ExecStart=python3 poll.py --daemon，Restart=always")
    uid = os.getuid()
    items = plists()
    if a.action == "status":
        for p, d in items:
            pid = label_loaded(d["Label"])
            st = "没加载" if pid is None else (f"在跑 pid {pid}" if pid else "已加载，未运行")
            print(f"{d['Label']}: {st}  {p}{'' if p.exists() else '（文件不存在）'}")
        return
    if a.action == "install":
        if a.print:
            for p, d in items:
                print(f"# {p}\n{plistlib.dumps(d).decode()}")
            return
        if str(CFG.CODE_DIR).startswith("/Volumes/") and not a.force:
            sys.exit(f"代码在 {CFG.CODE_DIR}（外接卷），launchd 下可能读不到。git clone 到 ~ 下面再装，或加 --force")
        for p, d in items:
            if p.exists() and not ours(p) and not a.force:
                sys.exit(f"{p} 已存在且不是这份代码装的（可能是另一套部署）；确认要覆盖再加 --force")
        LAUNCH_AGENTS.mkdir(parents=True, exist_ok=True)
        CFG.STATE_DIR.mkdir(parents=True, exist_ok=True)
        for p, d in items:
            if p.exists():
                print(f"备份 {p} → {backup(p)}")
            tmp = p.with_suffix(".tmp")
            tmp.write_bytes(plistlib.dumps(d))
            tmp.replace(p)
            print(f"已写 {p}")
            if not a.no_load:
                run(["/bin/launchctl", "bootout", f"gui/{uid}/{d['Label']}"], timeout=20)
                r = run(["/bin/launchctl", "bootstrap", f"gui/{uid}", str(p)], timeout=20)
                print(f"  加载 {d['Label']}：{'ok' if r.returncode == 0 else (r.stderr or r.stdout).strip()}")
        if not a.no_load:
            print(f"日志：{CFG.STATE_DIR}/poll.log、{CFG.STATE_DIR}/launchd.log；在群里发一句话试试")
        return
    if a.action == "uninstall":
        for p, d in items:
            if p.exists() and not ours(p) and not a.force:
                print(f"跳过 {p}：不是这份代码装的（加 --force 强制）")
                continue
            if not a.no_load:
                run(["/bin/launchctl", "bootout", f"gui/{uid}/{d['Label']}"], timeout=20)
            if p.exists():
                print(f"已停止并备份 {p} → {backup(p)}")


# ---------- skill ----------

def cmd_skill(a):
    d = Path.home() / ".claude/skills/tg-send"
    md, sp = d / "SKILL.md", d / "send.py"
    text = (CFG.CODE_DIR.parent / "templates" / "SKILL.md").read_text().replace("{{SEND}}", str(sp))
    d.mkdir(parents=True, exist_ok=True)
    if md.exists() and md.read_text() != text:
        if not a.force:
            sys.exit(f"{md} 已存在且内容不同（加 --force 先备份再覆盖）")
        print(f"备份 {md} → {backup(md)}")
    md.write_text(text)
    target = CFG.CODE_DIR / "send.py"
    if sp.is_symlink() and Path(os.readlink(sp)) == target:
        pass
    else:
        if sp.exists() or sp.is_symlink():
            if not a.force:
                sys.exit(f"{sp} 已存在（加 --force 先备份再换成软链接）")
            print(f"备份 {sp} → {backup(sp)}")
        sp.symlink_to(target)
    print(f"已安装技能：{md}\n  send.py → {target}")


# ---------- main ----------

def main():
    ap = argparse.ArgumentParser(prog="tgc", description="tg-claude 安装与体检")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init", help="写配置文件")
    p.add_argument("--chat", action="append", required=True, help="调度群 id（可重复）")
    p.add_argument("--user", action="append", required=True, help="允许的用户 id（可重复，只填你自己）")
    p.add_argument("--tz")
    p.add_argument("--claude", help="claude 可执行文件路径（默认自动找）")
    p.add_argument("--state-dir", default="~/.local/state/tg-claude")
    p.add_argument("--cwd", default="~/tg-work", help="新任务默认工作目录")
    p.add_argument("--trust-root", action="append", help="另外允许预信任的根目录（可重复）")
    p.add_argument("--env-file", default="~/.config/tg-claude/secrets.env")
    p.add_argument("--label", default="tg-claude", help="launchd 标签")
    p.add_argument("--launch-via", choices=["direct", "ssh"], default="direct")
    p.add_argument("--ssh-key", default="~/.ssh/id_ed25519")
    p.add_argument("--ssh-target")
    p.add_argument("--force", action="store_true")
    sub.add_parser("token", help="写 bot token（从标准输入，不回显）")
    p = sub.add_parser("ids", help="列出 bot 最近见过的群和用户 id")
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("doctor", help="体检")
    p.add_argument("--offline", action="store_true", help="不连 Telegram")
    p = sub.add_parser("service", help="macOS launchd 服务")
    p.add_argument("action", choices=["install", "uninstall", "status"])
    p.add_argument("--print", action="store_true", help="只打印 plist，不写")
    p.add_argument("--no-load", action="store_true", help="只写/删文件，不调 launchctl")
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("skill", help="安装 tg-send 技能")
    p.add_argument("action", choices=["install"])
    p.add_argument("--force", action="store_true")
    a = ap.parse_args()
    {"init": cmd_init, "token": cmd_token, "ids": cmd_ids, "doctor": cmd_doctor,
     "service": cmd_service, "skill": cmd_skill}[a.cmd](a)


if __name__ == "__main__":
    main()
