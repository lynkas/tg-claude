#!/usr/bin/env python3
"""启动/续接 TG 发起的 Claude 后台会话的唯一入口（调度会话和 poll.py 都用它）。只用标准库。

  tg-run.py new    --chat C --msg M --name tg-M [--cwd DIR] [--model M] [--summary S]  "<任务说明>"
  tg-run.py resume --chat C --msg M --session <id 或会话名>            [--summary S]  "<说明>"
  tg-run.py note   --chat C --msg M --name <会话名>                                     # 只更新抄送目标（转给正在跑的会话后用）
  以上都可加 --thread T（Telegram 话题 id）：hook 的抄送、权限按钮发到该话题。

做的事：
  1. cwd 先过 trust.py（~ 下子目录、配置的 trust_roots 下），免得后台会话卡在信任提示；默认配置的 default_cwd。
  2. 写 sessions/<名>.json（群、回复哪条、会话 id）和 sessions/<名>.settings.json（只给这个会话的 hooks：
     权限按钮、回合结束抄送、出错提示，见 tg-hook.py），启动时 --settings 挂上。全局 settings.json 不动。
  3. claude --bg（-n 名、bypassPermissions、--settings）；resume 用 --resume <完整 session id>。
  4. 追加 routes.jsonl（带 chat、session_id），之后用户回复这条消息时 poll.py 能直接续接。
说明正文可用 "-" 从 stdin 读。成功打印「<短 id> <会话名>」，失败非 0 退出并打印原因。
"""
import argparse, json, os, re, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tgconf as CFG

os.environ["TZ"] = CFG.TZ
time.tzset()
CODE = CFG.CODE_DIR
HERE = CFG.STATE_DIR
SESS = HERE / "sessions"
ROUTES = HERE / "routes.jsonl"
CLAUDE = CFG.CLAUDE
DEFAULT_CWD = CFG.DEFAULT_CWD
ALLOWED_CHATS = CFG.DISPATCH_CHATS
HOOK = CODE / "tg-hook.py"


def die(msg):
    print(msg, file=sys.stderr)
    sys.exit(1)


def agents():
    r = subprocess.run([CLAUDE, "agents", "--json", "--all"], capture_output=True, text=True, timeout=30)
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return []


def find_agent(key):
    """按完整/短 session id 或会话名找后台会话（取最近的）。"""
    hits = [a for a in agents() if key in (a.get("id"), a.get("sessionId"), a.get("name"))]
    return max(hits, key=lambda a: a.get("startedAt") or 0) if hits else None


def settings_file(name):
    cmd = f"{CFG.q(sys.executable)} {CFG.q(HOOK)} --name {CFG.q(name)}"
    hk = lambda t=None: [{"hooks": [dict({"type": "command", "command": cmd}, **({"timeout": t} if t else {}))]}]
    s = {"hooks": {"PermissionRequest": hk(660), "Stop": hk(60), "StopFailure": hk(60), "Notification": hk(60)}}
    p = SESS / f"{name}.settings.json"
    p.write_text(json.dumps(s, ensure_ascii=False, indent=1))
    return p


def save_state(name, chat, msg, **extra):
    SESS.mkdir(exist_ok=True)
    p = SESS / f"{name}.json"
    try:
        st = json.loads(p.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        st = {}
    st.update({"name": name, "chat": chat, "reply_to": msg, "updated": time.strftime("%Y-%m-%d %H:%M")},
              **{k: v for k, v in extra.items() if v is not None})
    p.write_text(json.dumps(st, ensure_ascii=False, indent=1))
    return st


def route(msg, chat, action, name, sid, cwd, summary, thread=None):
    rec = {"msg_id": msg, "chat": chat, "time": time.strftime("%Y-%m-%d %H:%M"), "action": action,
           "target": name, "session_id": sid, "cwd": str(cwd), "summary": summary}
    if thread:
        rec["thread"] = thread
    with open(ROUTES, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def run_bg(cwd, args):
    r = subprocess.run([CLAUDE, "--bg", *args], cwd=cwd, capture_output=True, text=True, timeout=90,
                       stdin=subprocess.DEVNULL)
    out = r.stdout + r.stderr
    m = re.search(r"claude attach ([0-9a-f]{8})", out)
    if r.returncode != 0 or not m:
        die(f"claude --bg 失败 rc={r.returncode}: {out[-600:]}")
    return m.group(1)


def trust(cwd):
    r = subprocess.run([sys.executable, str(CODE / "trust.py"), str(cwd)], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:   # 如 ~ 本身不能预信任：只提示，照常启动（失败时 run_bg 会报出原因）
        print(f"（trust.py 未信任：{(r.stdout + r.stderr).strip()}）", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["new", "resume", "note"])
    ap.add_argument("--chat", type=int, required=True)
    ap.add_argument("--msg", type=int, required=True)
    ap.add_argument("--name")
    ap.add_argument("--session")
    ap.add_argument("--cwd")
    ap.add_argument("--model")
    ap.add_argument("--summary", default="")
    ap.add_argument("--thread", type=int, help="Telegram 话题 id（hook 的抄送、权限按钮发到这个话题）")
    ap.add_argument("--permission-mode", default="bypassPermissions")
    ap.add_argument("prompt", nargs="?")
    a = ap.parse_intermixed_args()
    if a.chat not in ALLOWED_CHATS:
        die(f"不认识的群 {a.chat}")
    prompt = sys.stdin.read() if a.prompt == "-" else a.prompt

    if a.mode == "note":
        if not a.name:
            die("note 要 --name")
        st = save_state(a.name, a.chat, a.msg, **({"thread": a.thread} if a.thread else {}))
        route(a.msg, a.chat, "send", a.name, st.get("session_id"), st.get("cwd", ""), a.summary, a.thread)
        print(f"{st.get('short_id', '')} {a.name}")
        return

    if not prompt or not prompt.strip():
        die("缺任务说明")

    if a.mode == "new":
        name = a.name or f"tg-{a.msg}"
        cwd = Path(a.cwd).expanduser().resolve() if a.cwd else DEFAULT_CWD
        if not cwd.is_dir():
            die(f"目录不存在：{cwd}")
        trust(cwd)
        save_state(name, a.chat, a.msg, cwd=str(cwd), thread=a.thread)
        args = ["-n", name, "--permission-mode", a.permission_mode, "--settings", str(settings_file(name))]
        if a.model:
            args += ["--model", a.model]
        short = run_bg(cwd, args + [prompt])
        ag = find_agent(short) or {}
        save_state(name, a.chat, a.msg, short_id=short, session_id=ag.get("sessionId"), cwd=str(cwd))
        route(a.msg, a.chat, "new", name, ag.get("sessionId"), cwd, a.summary, a.thread)
        print(short, name)
        return

    # resume
    if not a.session:
        die("resume 要 --session")
    ag = find_agent(a.session)
    if not ag:
        die(f"找不到会话 {a.session}")
    if ag.get("state") == "working":
        die(f"会话 {ag.get('id')} 正在运行，请用 SendMessage 转给它，再跑 tg-run.py note")
    name = a.name or ag.get("name") or ag["id"]
    name = re.sub(r"[^\w.-]", "-", name)[:60]
    cwd = Path(ag.get("cwd") or DEFAULT_CWD)
    trust(cwd)
    save_state(name, a.chat, a.msg, cwd=str(cwd), session_id=ag["sessionId"], thread=a.thread)
    args = ["--resume", ag["sessionId"], "--permission-mode", a.permission_mode,
            "--settings", str(settings_file(name))]
    short = run_bg(cwd, args + [prompt])
    new = find_agent(short) or {}   # --resume 会分叉出新的 session id，之后续接要用新的
    sid = new.get("sessionId") or ag["sessionId"]
    save_state(name, a.chat, a.msg, short_id=short, session_id=sid)
    route(a.msg, a.chat, "resume", name, sid, cwd, a.summary, a.thread)
    print(short, name)


if __name__ == "__main__":
    main()
