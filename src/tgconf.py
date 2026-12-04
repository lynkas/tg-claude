"""tg-claude 配置。只用标准库，兼容 Python 3.9（macOS 自带的 /usr/bin/python3）。

查找顺序：环境变量 TG_CLAUDE_CONFIG → ~/.config/tg-claude/config.json。
找不到配置文件时只用下面的默认值（不含任何个人信息；群、用户必须在配置里给）。

密钥（bot token）不放在配置里：读 telegram.env_file 指向的 env 文件（TG_BOT_TOKEN=…，只解析不执行），
环境变量 TG_BOT_TOKEN 优先。示例见 examples/config.example.json。
"""
import json
import os
import shlex
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent

DEFAULTS = {
    "general": {
        "timezone": "UTC",
        "state_dir": "~/.local/state/tg-claude",   # tasks.json、routes.jsonl、sessions/ 等运行状态
        "default_cwd": "~/tg-work",                 # 新任务默认工作目录（要已被 Claude Code 信任）
        "trust_roots": [],                          # 除 ~ 下子目录外，trust.py 还允许信任的根目录
        "service_label": "tg-claude",               # launchd 标签（看门狗重启用）
        "language": "zh",
    },
    "telegram": {
        "env_file": "~/.config/tg-claude/secrets.env",
        "dispatch_chats": [],      # 免 @ 的调度群（supergroup id）
        "allowed_users": [],       # 只认这些用户 id
        "legacy_listen": False,    # env 文件里 TG_CHAT_ID 指的旧群是否还接收 @claude 指令
        "prefix": "@claude",
        "board_topic": "📋 任务看板",
        "api_base": "https://api.telegram.org",
    },
    "claude": {
        "bin": "claude",
        "dispatch_model": "sonnet",
        # direct：直接跑；ssh：经 ssh 回本机跑（macOS launchd 下直接跑 claude 会因 TCC 卡住时用）
        "launch_via": "direct",
        "ssh_key": "~/.ssh/id_ed25519",
        "ssh_target": "",          # 如 user@localhost；空 = $USER@localhost
        "projects_dir": "~/.claude/projects",
    },
    "media": {
        "inbox": "",               # 空 = <state_dir>/inbox
        "whisper": "",             # whisper.cpp 的 whisper-cli 路径；空 = 不转写
        "ffmpeg": "ffmpeg",
        "whisper_model": "",
        "whisper_lang": "zh",
    },
    "prompt": {
        "local_file": "~/.config/tg-claude/prompt.local.md",   # 个人约定，追加在调度规则后面
    },
}


def _merge(a, b):
    out = dict(a)
    for k, v in (b or {}).items():
        out[k] = _merge(a[k], v) if isinstance(v, dict) and isinstance(a.get(k), dict) else v
    return out


def config_path():
    return Path(os.environ.get("TG_CLAUDE_CONFIG") or "~/.config/tg-claude/config.json").expanduser()


def _load():
    p = config_path()
    raw = json.loads(p.read_text()) if p.is_file() else {}
    return _merge(DEFAULTS, raw)


C = _load()
G, T, CL, M = C["general"], C["telegram"], C["claude"], C["media"]


def _p(s):
    return Path(os.path.expandvars(str(s))).expanduser()


TZ = G["timezone"]
STATE_DIR = _p(os.environ.get("TG_CLAUDE_STATE") or G["state_dir"])
DEFAULT_CWD = _p(G["default_cwd"])
TRUST_ROOTS = [_p(x) for x in G["trust_roots"]]
SERVICE_LABEL = G["service_label"]

ENV_FILE = _p(os.environ.get("TG_ENV_FILE") or T["env_file"])
DISPATCH_CHATS = set(int(x) for x in T["dispatch_chats"])
MAIN_CHAT = int(T["dispatch_chats"][0]) if T["dispatch_chats"] else None   # 看板、看门狗告警发在这里
ALLOWED_USERS = set(int(x) for x in T["allowed_users"])
LEGACY_LISTEN = bool(T["legacy_listen"])
PREFIX = T["prefix"]
BOARD_TOPIC = T["board_topic"] or None
API_BASE = T["api_base"].rstrip("/")

CLAUDE = str(_p(CL["bin"])) if "/" in CL["bin"] else CL["bin"]
DISPATCH_MODEL = os.environ.get("TG_CLAUDE_MODEL") or CL["dispatch_model"]
PROJECTS = _p(CL["projects_dir"])

INBOX = _p(M["inbox"]) if M["inbox"] else STATE_DIR / "inbox"
WHISPER = str(_p(M["whisper"])) if M["whisper"] else ""
FFMPEG = M["ffmpeg"]
WHISPER_MODEL = _p(M["whisper_model"]) if M["whisper_model"] else None
WHISPER_LANG = M["whisper_lang"]

SEND = CODE_DIR / "send.py"
LOCAL_PROMPT = _p(C["prompt"]["local_file"])


def shell():
    """返回一个前缀列表，后面接一条 shell 命令字符串即可执行：SHELL + ["cd ~ && claude …"]。"""
    if CL["launch_via"] == "ssh":
        target = CL["ssh_target"] or f"{os.environ.get('USER', '')}@localhost"
        return ["/usr/bin/ssh", "-F", "/dev/null", "-i", str(_p(CL["ssh_key"])),
                "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "BatchMode=yes",
                "-o", "ControlMaster=no", "-o", "ConnectTimeout=15",
                "-o", "UserKnownHostsFile=" + str(_p("~/.ssh/known_hosts")), target]
    return ["/bin/sh", "-c"]


SHELL = shell()


def read_env():
    """解析 env 文件（不执行）。返回 dict；环境变量 TG_BOT_TOKEN / TG_CHAT_ID 优先。"""
    conf = {}
    if ENV_FILE.is_file():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                conf[k.strip()] = v.strip().strip("'\"")
    for k in ("TG_BOT_TOKEN", "TG_CHAT_ID"):
        if os.environ.get(k):
            conf[k] = os.environ[k]
    return conf


def prompt_vars():
    """listener-prompt 模板里的占位符。"""
    return {
        "CODE": str(CODE_DIR), "STATE": str(STATE_DIR), "SEND": str(SEND),
        "CHAT": str(MAIN_CHAT), "USERS": ", ".join(str(u) for u in sorted(ALLOWED_USERS)),
        "DEFAULT_CWD": str(DEFAULT_CWD),
        "TRUST_ROOTS": "、".join(f"`{p}`" for p in TRUST_ROOTS) or "（无）",
        "TZ": TZ,
    }


def render_prompt():
    """把 templates/listener-prompt.md 的 {{占位符}} 填好，追加个人约定文件，写到状态目录，返回路径。"""
    tpl = (CODE_DIR.parent / "templates" / "listener-prompt.md").read_text()
    for k, v in prompt_vars().items():
        tpl = tpl.replace("{{" + k + "}}", v)
    if LOCAL_PROMPT.is_file():
        tpl += "\n\n## 本机约定（prompt.local.md）\n\n" + LOCAL_PROMPT.read_text()
    out = STATE_DIR / "listener-prompt.rendered.md"
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(tpl)
    tmp.replace(out)
    return out


def q(s):
    return shlex.quote(str(s))


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["--show"]:   # 打印生效配置（不含密钥）
        print(json.dumps({"config": str(config_path()), **C}, ensure_ascii=False, indent=2))
