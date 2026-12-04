#!/usr/bin/env python3
"""TG 发起的 Claude 会话专用 hook（由 tg-run.py 用 --settings 挂到单个会话上，不进全局 settings.json）。

用法（hook 命令行）：tg-hook.py --name <会话名>
  会话名对应 sessions/<名>.json：{"chat":…, "reply_to":…, "name":…, "session_id":…}，
  每次有新消息转给该会话时由 tg-run.py 更新，所以抄送总是回复用户最新那条消息。

事件：
  PermissionRequest → 在群里发权限请求 + 按钮 [允许一次][允许并记住][拒绝]，等 poll.py 写回
                      decisions/<rid>.json；WAIT 秒没人点按拒绝。
  Stop              → 本回合没发过 TG（transcript 里没有 send.py 调用）时，把最后的回复截短抄送。
  StopFailure       → 会话因 API 错误停下，发一条提示。
  Notification      → 只转发 elicitation 类（MCP 要求填写）；权限提示由 PermissionRequest 处理，空闲提示不转。
任何异常都只记日志、正常退出，不能让 hook 本身卡住会话。只用标准库。
"""
import argparse, json, os, re, sys, time, urllib.parse, urllib.request, uuid
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tgconf as CFG

os.environ["TZ"] = CFG.TZ
time.tzset()
HERE = CFG.STATE_DIR
SESS = HERE / "sessions"
DEC = HERE / "decisions"
LOG = HERE / "hook.log"
ENV_FILE = CFG.ENV_FILE
ALLOWED_CHATS = CFG.DISPATCH_CHATS
WAIT = 600            # 等按钮的秒数；settings 里 hook timeout 设 660
CHOICES = [("a", "允许一次"), ("s", "允许并记住"), ("d", "拒绝")]


def log(msg):
    with open(LOG, "a") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")


def token():
    t = CFG.read_env().get("TG_BOT_TOKEN")
    if t:
        return t
    raise RuntimeError("没有 TG_BOT_TOKEN")


def api(method, **fields):
    data = urllib.parse.urlencode({k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
                                   for k, v in fields.items()}).encode()
    with urllib.request.urlopen(f"{CFG.API_BASE}/bot{token()}/{method}", data=data, timeout=30) as r:
        d = json.load(r)
    if not d.get("ok"):
        raise RuntimeError(f"{method}: {d.get('description')}")
    return d["result"]


SECRET = re.compile(r"(?i)((?:token|secret|passw(?:or)?d|api[_-]?key|authorization|bearer)\s*[=:]?\s*)(\S+)"
                    r"|\b(sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{20,}|[A-Za-z0-9+/_-]{40,})\b")


def mask(s):
    return SECRET.sub(lambda m: (m.group(1) + "***") if m.group(1) else "***", s)


def cut(s, n):
    s = str(s)
    return s if len(s) <= n else s[:n] + "…"


def send(st, text, markup=None, reply=True, silent=False):
    f = {"chat_id": st["chat"], "text": cut(text, 3900),
         "link_preview_options": {"is_disabled": True}}
    if silent:   # 消息 1583：确认性/抄送类静音，只有要用户处理的才响铃
        f["disable_notification"] = "true"
    if st.get("thread"):
        f["message_thread_id"] = st["thread"]
    if reply and st.get("reply_to"):
        f["reply_parameters"] = {"message_id": st["reply_to"], "allow_sending_without_reply": True}
    if markup:
        f["reply_markup"] = markup
    r = api("sendMessage", **f)
    try:   # 页脚（任务+结论）保持在最底部；看板话题里的到点清理
        sys.path.insert(0, str(CFG.CODE_DIR))
        import footer
        footer.note_sent(st["chat"], r)
        th = r.get("message_thread_id") if r.get("is_topic_message") else None
        footer.bump(st["chat"], th, lambda m, fl: api(m, **fl), None)
    except Exception as e:
        log(f"页脚处理失败 {e!r}"[:200])
    return r


def summarize(tool, inp):
    if tool == "Bash":
        return "命令：" + cut(inp.get("command", ""), 600) + (f"\n说明：{inp['description']}" if inp.get("description") else "")
    for k in ("file_path", "notebook_path", "path", "url"):
        if inp.get(k):
            return f"{k}：{inp[k]}"
    return "参数：" + cut(json.dumps(inp, ensure_ascii=False), 600)


def on_permission(st, ev):
    tool = ev.get("tool_name", "?")
    rid = uuid.uuid4().hex[:10]
    DEC.mkdir(exist_ok=True)
    body = mask(summarize(tool, ev.get("tool_input") or {}))
    text = (f"🔐 权限请求（{WAIT // 60} 分钟内不点按拒绝）\n会话：{st['name']}\n工具：{tool}\n{body}\n"
            f"目录：{ev.get('cwd', '')}")
    kb = {"inline_keyboard": [[{"text": t, "callback_data": f"p:{rid}:{c}"} for c, t in CHOICES]]}
    req = {"rid": rid, "name": st["name"], "session_id": ev.get("session_id"), "chat": st["chat"],
           "tool": tool, "created": time.time(), "text": text}
    (DEC / f"{rid}.req.json").write_text(json.dumps(req, ensure_ascii=False))
    msg = send(st, text, kb)
    req["message_id"] = msg["message_id"]
    (DEC / f"{rid}.req.json").write_text(json.dumps(req, ensure_ascii=False))
    log(f"{st['name']} 权限请求 {rid} {tool}")
    dfile = DEC / f"{rid}.json"
    end = time.time() + WAIT
    while time.time() < end and not dfile.exists():
        time.sleep(1)
    choice = "timeout"
    if dfile.exists():
        try:
            choice = json.loads(dfile.read_text()).get("d", "d")
        except json.JSONDecodeError:
            choice = "d"
    else:
        (DEC / f"{rid}.json").write_text(json.dumps({"d": "timeout"}))   # 占位，之后点按钮会被 poll.py 判为过期
        try:
            api("editMessageText", chat_id=st["chat"], message_id=msg["message_id"],
                text=cut(text, 3800) + "\n→ 超时，已拒绝", reply_markup={"inline_keyboard": []})
        except Exception as e:
            log(f"超时改消息失败 {e!r}")
    log(f"{st['name']} 权限 {rid} 决定 {choice}")
    if choice in ("a", "s"):
        dec = {"behavior": "allow"}
        if choice == "s" and ev.get("permission_suggestions"):
            dec["updatedPermissions"] = ev["permission_suggestions"]
    else:
        dec = {"behavior": "deny",
               "message": "用户在 Telegram 上拒绝了" if choice == "d" else "Telegram 上 10 分钟没人批准，已自动拒绝"}
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": dec}}))


def sent_tg_this_turn(path):
    """transcript 里最后一条用户输入之后，有没有调用过 send.py / tg-send。"""
    try:
        lines = Path(path).read_text().splitlines()[-400:]
    except Exception:
        return False
    used = False
    for line in lines:
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        c = (e.get("message") or {}).get("content")
        if e.get("type") == "user":
            if isinstance(c, str) or (isinstance(c, list) and any(b.get("type") == "text" for b in c if isinstance(b, dict))):
                used = False   # 新一轮用户输入
        elif e.get("type") == "assistant" and isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and b.get("type") == "tool_use" and re.search(
                        r"tg-send|send\.py", json.dumps(b.get("input", {}), ensure_ascii=False)):
                    used = True
    return used


def on_stop(st, ev):
    if ev.get("stop_hook_active") or sent_tg_this_turn(ev.get("transcript_path", "")):
        return
    last = (ev.get("last_assistant_message") or "").strip()
    if not last:
        return
    send(st, f"（自动抄送：本回合没有发 TG，以下是最后的回复）\n会话：{st['name']}\n{mask(cut(last, 1500))}",
         silent="结论" not in last)
    log(f"{st['name']} Stop 抄送")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True)
    a = ap.parse_args()
    try:
        ev = json.loads(sys.stdin.read() or "{}")
        st = json.loads((SESS / f"{a.name}.json").read_text())
        if st.get("chat") not in ALLOWED_CHATS:
            return
        e = ev.get("hook_event_name")
        if e == "PermissionRequest":
            try:
                on_permission(st, ev)
            except Exception as ex:   # 发不出 TG 就拒绝，不让会话静默卡在权限提示上
                log(f"{a.name} 权限请求失败，自动拒绝 {ex!r}"[:500])
                print(json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {
                    "behavior": "deny", "message": f"权限请求没能发到 Telegram（{ex!r}），已自动拒绝"[:300]}}}))
        elif e == "Stop":
            on_stop(st, ev)
        elif e == "StopFailure":
            send(st, f"⚠️ 会话因错误停下\n会话：{st['name']}\n{cut(ev.get('error') or ev.get('message') or ev, 500)}")
        elif e == "Notification" and ev.get("notification_type") not in ("permission_prompt", "idle_prompt", None):
            send(st, f"🤔 会话在等你\n会话：{st['name']}\n{cut(ev.get('message', ''), 800)}")
    except Exception as e:
        log(f"{a.name} hook 出错 {e!r}"[:500])


if __name__ == "__main__":
    main()
