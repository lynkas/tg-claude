#!/usr/bin/env python3
"""Telegram 群 → Claude 调度会话。只用标准库。

launchd/systemd 常驻（KeepAlive），用 getUpdates 长轮询（消息到达即返回，约 1 秒延迟）：
  1. 只留：调度群（配置 dispatch_chats，免 @）或旧群（TG_CHAT_ID）+ 允许的发送者 +（以 @claude 开头，或是在回复 bot 发的 #claude 消息，
     或是在回复用户自己以前派过的消息——按 routes.jsonl 查到目标会话）。入队即对原消息打 👀（不经模型）。
  2. 没有这样的消息 → 继续等，不启动 Claude。
  3. 有 → 存进 pending.json，后台起一个 `poll.py --dispatch`：
     唤起固定的调度会话（claude -p --resume <id>；launch_via=ssh 时经 ssh 回本机，避开 launchd 的 TCC 限制），
     由它把任务发给已有会话或新建 `claude --bg` 会话；结论/问题由执行会话回复到群里。
调度进程有锁，同一时间只跑一个；跑着的时候新消息照常入队，下次再处理。

凭证：读配置 telegram.env_file 的 TG_BOT_TOKEN / TG_CHAT_ID（只解析，不打印）。
手动：poll.py --daemon（launchd 用）  --once（只拉一次）  --status（看状态）  --dispatch（立即处理队列）
"""
import fcntl, json, os, re, subprocess, sys, time, urllib.parse, urllib.request, uuid
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tgconf as CFG

os.environ["TZ"] = CFG.TZ   # 日志、消息时间一律埃德蒙顿时间
time.tzset()

CODE = CFG.CODE_DIR
HERE = CFG.STATE_DIR                 # 运行状态目录（和代码分开）
STATE = HERE / "state.json"          # offset、调度会话 id
PENDING = HERE / "pending.json"      # 待调度的消息
LOG = HERE / "poll.log"
ENV_FILE = CFG.ENV_FILE
SEND = CFG.SEND
CLAUDE = CFG.CLAUDE
PROMPT_FILE = None   # 每次调度用 CFG.render_prompt() 生成
ROUTES = HERE / "routes.jsonl"       # 调度会话的分派记录
SESS = HERE / "sessions"             # TG 会话状态（tg-run.py 写），按会话名
DEC = HERE / "decisions"             # 权限按钮：<rid>.req.json（tg-hook.py 写）/ <rid>.json（这里写决定）
TG_RUN = CODE / "tg-run.py"
BOARD_PY = CODE / "board.py"         # 看板、接单回执、/tasks 按钮、话题、自动收尾（子进程，出错不影响这里）
TASKS = HERE / "tasks.json"          # board.py 写：session_id → 任务（含话题 thread）
BOARD_EVERY = 60                     # 看板刷新间隔（秒）
CLEAN_DELAY = 180                    # 任务目录（看板）话题里发错的消息，处理完多久后删（秒）
# 经 ssh 本机跑 claude：避开 launchd 的 TCC 限制。-F /dev/null 不读 ~/.ssh/config（其 Include 可能在 launchd 读不了的位置）
SSH = CFG.SHELL   # ["/bin/sh","-c"] 或 ssh 回本机（见 tgconf.shell）

ALLOWED_USERS = CFG.ALLOWED_USERS          # 只认群主（用户本人）
# 免 @ 群：群里用户本人发的每条消息都当指令（旧群 TG_CHAT_ID 仍按 @claude/回复规则）
DISPATCH_CHATS = CFG.DISPATCH_CHATS    # 免 @ 的调度群（supergroup）
# 旧群（env 文件的 TG_CHAT_ID）是否还接收 @claude 指令（配置 legacy_listen）；
# 改配置后重启服务生效。
LEGACY_LISTEN = CFG.LEGACY_LISTEN
PREFIX = CFG.PREFIX
DISPATCH_MODEL = CFG.DISPATCH_MODEL
DISPATCH_TIMEOUT = 20 * 60
LONG_POLL = 50
MAX_ATTEMPTS = 8                     # 非限额失败：指数退避（1、2、4、8、16、30、30 分钟），约 1.5 小时后才放弃
BACKOFF_MAX = 30 * 60
LIMIT_FALLBACK = 30 * 60             # 限额提示里解析不出重置时间时，多久后再试
# reaction 只能用 Telegram 规定的那组 emoji（没有 ✅），bot 每条消息只能放 1 个
REACT_QUEUED, REACT_FAILED, REACT_LIMIT = "👀", "😢", "😴"   # 完成时的 👌 由 send.py --reply-to 打；😴 = 额度用完排队中

# 附件：入队时只记元数据（不阻塞轮询），调度前下载到 INBOX、语音本地转写（whisper.cpp，不发外部服务）
INBOX = CFG.INBOX
INBOX_KEEP_DAYS = 7
MAX_FILE = 20 * 1024 * 1024          # Bot API getFile 本身也只能下 20MB
WHISPER = CFG.WHISPER            # 空 = 不转写
FFMPEG = CFG.FFMPEG
WHISPER_MODEL = CFG.WHISPER_MODEL
MAX_TRANSCRIBE_SEC = 15 * 60
SPEECH_KINDS = {"voice", "audio", "video_note", "video"}
MEDIA_EXT = {"voice": ".ogg", "audio": ".mp3", "photo": ".jpg", "video": ".mp4", "video_note": ".mp4",
             "animation": ".mp4", "sticker": ".webp", "document": ""}


def log(msg):
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    with open(LOG, "a") as f:
        f.write(f"{ts} {msg}\n")


def load_json(p, default):
    try:
        return json.loads(p.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(p, obj):
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1))
    tmp.replace(p)


class Lock:
    def __init__(self, name, block=True):
        self.f = open(HERE / f".{name}.lock", "w")
        self.block = block

    def __enter__(self):
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | (0 if self.block else fcntl.LOCK_NB))
            return True
        except BlockingIOError:
            return False

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)


def conf():
    c = CFG.read_env()
    return c["TG_BOT_TOKEN"], int(c.get("TG_CHAT_ID") or 0)   # TG_CHAT_ID：旧群（可没有）


def tg(token, method, **params):
    url = f"{CFG.API_BASE}/bot{token}/{method}?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=int(params.get("timeout", 0)) + 20) as r:
        d = json.load(r)
    if not d.get("ok"):
        raise RuntimeError(f"{method}: {d.get('description')}")
    return d["result"]


def react(token, chat, msg_id, emoji):
    """给消息打 reaction（顶替原有的）。失败只记日志，不影响主流程。
    新群（DISPATCH_CHATS）不打任何 reaction（消息 517：都在话题里对话，有即时回执和状态行，reaction 不再需要）。"""
    if chat in DISPATCH_CHATS:
        return
    try:
        tg(token, "setMessageReaction", chat_id=chat, message_id=msg_id,
           reaction=json.dumps([{"type": "emoji", "emoji": emoji}] if emoji else []))
    except Exception as e:
        log(f"reaction {emoji} msg {msg_id} 失败: {e!r}"[:300])


def find_route(msg_id, chat, legacy_chat):
    """routes.jsonl 里 (chat, msg_id) 最后一条分派记录（没有返回 None）。
    message_id 只在单个群内唯一；没有 chat 字段的旧记录当作旧群 legacy_chat。"""
    found = None
    try:
        for line in ROUTES.read_text().splitlines():
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("msg_id") == msg_id and r.get("chat", legacy_chat) == chat:
                found = r
    except FileNotFoundError:
        pass
    return found


def notify(text, reply_to=None, emoji=None, chat=None, thread=None):
    cmd = [sys.executable, str(SEND), "--notify", "会话：tg-dispatch\n" + text]   # 告警/失败：响铃
    if reply_to:
        cmd[2:2] = ["--reply-to", str(reply_to), "--react", emoji or "none"]
    env = dict(os.environ, **({"TG_CHAT_ID": str(chat)} if chat else {}))
    env.pop("TG_THREAD_ID", None)
    if thread:
        env["TG_THREAD_ID"] = str(thread)
    subprocess.run(cmd, capture_output=True, timeout=60, env=env)


# ---------- 轮询 ----------

_seen_chats = set()


def log_unknown_chat(u, known):
    """非调度群、非旧群的更新：只记 chat id/类型/标题（每个 chat 每进程记一次），不处理、不回复。"""
    for k in ("message", "channel_post", "my_chat_member"):
        c = (u.get(k) or {}).get("chat") or {}
        cid = c.get("id")
        if cid is not None and cid != known and cid not in DISPATCH_CHATS and (cid, k) not in _seen_chats:
            _seen_chats.add((cid, k))
            log(f"未知 chat: id={cid} type={c.get('type')} title={c.get('title')!r} update={k}")

def strip_prefix(text):
    t = text.lstrip()
    if t.lower().startswith(PREFIX) and not t[len(PREFIX):len(PREFIX) + 1].isalnum():
        return t[len(PREFIX):].lstrip(" :：,，\n")
    return None


SESSION_LINE = re.compile(r"^\s*会话：\s*(\S.*?)\s*$", re.M)   # 会话名可以带空格


def session_name_in(text):
    """消息里的「会话：名」：新格式在顶部（#标签之后的前几行），旧格式在末行；都没有就找任意位置的最后一个。"""
    head = "\n".join((text or "").splitlines()[:3])
    m = SESSION_LINE.search(head)
    if m:
        return m.group(1)
    ms = SESSION_LINE.findall(text or "") or re.findall(r"会话：\s*(\S+)", text or "")
    return ms[-1] if ms else None


def text_of(m):
    return m.get("text") or m.get("caption") or ""


# 敏感信息（手机号、验证码、密码）：照常交给会话处理，但日志里脱敏，并提示用户删除原消息
SENSITIVE = [
    ("验证码", re.compile(r"(验证码|校验码|动态码|确认码|\bcode\b|\botp\b|\bpin\b|passcode)\D{0,8}\d{4,8}(?!\d)", re.I)),
    ("密码", re.compile(r"(密码|口令|password|passwd|pwd)\s*(?:[:：=]|是|为)\s*[\w!@#$%^&*.+-]{4,}", re.I)),
    ("手机号", re.compile(r"(?<![\d.])(?:\+?86[-\s]?)?1[3-9]\d(?:[-\s]?\d{4}){2}(?![\d.])")),
    ("手机号", re.compile(r"(?<![\d.])(?:\+?1[-\s.]?)?\(?[2-9]\d{2}\)?[-\s.][2-9]\d{2}[-\s.]\d{4}(?![\d.])")),
    ("手机号", re.compile(r"\+\d{1,3}[\s-]?\d[\d\s-]{6,13}\d")),
    ("验证码", re.compile(r"^\s*\d{4,8}\s*$")),
]


def sensitive_kinds(text):
    return sorted({k for k, p in SENSITIVE if p.search(text or "")})


def mask(text):
    for _, p in SENSITIVE:
        text = p.sub("***", text or "")
    return text


def board_thread():
    """任务目录（看板）话题 id：board.py 建看板话题时记在 board.json，不写死。"""
    return load_json(HERE / "board.json", {}).get("thread")


def schedule_clean(chat, msg_id, delay=None):
    """看板话题里的消息：到点由 board.py refresh 删掉（用户消息要等处理完、不在 pending 里才删）。"""
    try:
        with Lock("clean"):
            p = HERE / "cleanup.json"
            d = load_json(p, [])
            d.append({"chat": chat, "msg_id": msg_id, "due": time.time() + (delay or CLEAN_DELAY), "user": True})
            save_json(p, d[-500:])
    except Exception as e:
        log(f"登记清理失败: {e!r}"[:200])


TASKS_CMD = re.compile(r"^\s*/tasks(@\w+)?(\s+done)?\s*$", re.I)   # /tasks done：看已完成/停止的


MSGLOG = HERE / "messages.jsonl"     # 用户消息原文（脱敏）和处理结果，保留 7 天（消息 491：日志不记原文导致丢了没法补救）


def msglog(i, status, **extra):
    try:
        rec = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "chat": i.get("chat"), "msg_id": i.get("msg_id"),
               "thread": i.get("thread"), "status": status, **extra}
        if status == "queued":
            rec["text"] = mask(i.get("text", ""))
            if i.get("reply_to"):
                rec["reply_to"] = i["reply_to"].get("msg_id")
        with open(MSGLOG, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        log(f"写 messages.jsonl 失败: {e!r}"[:200])


def prune_msglog(days=7):
    try:
        cut = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
        lines = [l for l in MSGLOG.read_text().splitlines() if l[7:17] >= cut]
        tmp = MSGLOG.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + ("\n" if lines else ""))
        tmp.replace(MSGLOG)
    except FileNotFoundError:
        pass
    except Exception as e:
        log(f"清理 messages.jsonl 失败: {e!r}"[:200])


def spawn_board(*args):
    """board.py 子进程（独立会话，不等它）。失败只记日志。"""
    try:
        subprocess.Popen([sys.executable, str(BOARD_PY), *map(str, args)], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        log(f"启动 board.py 失败: {e!r}"[:300])


def is_reply_to_claude(m):
    r = m.get("reply_to_message") or {}
    t = r.get("text") or r.get("caption") or ""
    # 旧消息以 #claude 开头；2026-12-03（消息 1583）起不加标签，认前几行的「会话：名」
    return r.get("from", {}).get("is_bot", False) and (t.lstrip().startswith("#claude") or bool(
        SESSION_LINE.search("\n".join(t.splitlines()[:3]))))


def poll(timeout=0):
    token, chat = conf()
    st = load_json(STATE, {})
    params = {"timeout": timeout,
              "allowed_updates": json.dumps(["message", "channel_post", "my_chat_member", "callback_query"])}
    if "offset" in st:
        params["offset"] = st["offset"]
    updates = tg(token, "getUpdates", **params)   # 长轮询期间不持锁
    if not updates:
        return bool(load_json(PENDING, []))
    with Lock("fetch"):
        st = load_json(STATE, {})
        new = []
        for u in updates:
            if u.get("callback_query"):
                cq = u["callback_query"]
                if (cq.get("data") or "").startswith("t:"):
                    spawn_board("cb", json.dumps(cq, ensure_ascii=False))   # 看板按钮：board.py 处理（含 answerCallbackQuery）
                else:
                    handle_callback(token, cq)
                continue
            log_unknown_chat(u, chat)
            m = u.get("message") or {}
            mchat = m.get("chat", {}).get("id")
            free = mchat in DISPATCH_CHATS      # 免 @ 群：每条都算
            if mchat != chat and not free:
                continue
            if mchat == chat and not free and not LEGACY_LISTEN:   # 旧群和调度群是同一个时按调度群处理
                if m.get("from", {}).get("id") in ALLOWED_USERS and (strip_prefix(text_of(m)) is not None
                                                                     or m.get("reply_to_message")):
                    log(f"旧群已停用，未处理 msg {m.get('message_id')}")
                continue
            if m.get("from", {}).get("is_bot") or m.get("sender_chat"):
                continue   # bot 自己/匿名管理员/频道身份发的一律不算（getUpdates 本就收不到 bot 自己的消息，这里兜底）
            text = m.get("text") or m.get("caption") or ""
            if not text.strip() and not media_of(m):
                # 服务消息（话题改名/关闭/置顶/改群名等）：不入队、不回执、不调度
                fte = m.get("forum_topic_edited")
                if fte and fte.get("name") and m.get("message_thread_id"):
                    spawn_board("topicname", "--chat", mchat, "--thread", m["message_thread_id"], "--name", fte["name"])
                if m.get("message_thread_id") and m.get("message_thread_id") == board_thread():
                    schedule_clean(mchat, m["message_id"], 30)
                continue
            # 话题（forum）：话题里的消息带 message_thread_id；没回复任何消息时 reply_to_message 是话题的创建消息，不算回复
            thread = m.get("message_thread_id") if m.get("is_topic_message") else None
            r = m.get("reply_to_message")
            if r and (r.get("forum_topic_created") or (thread and r.get("message_id") == thread)):
                m = dict(m)
                m.pop("reply_to_message")
                r = None
            in_board = bool(thread) and thread == board_thread()
            if in_board and m.get("from", {}).get("id") in ALLOWED_USERS:
                schedule_clean(mchat, m["message_id"])   # 任务目录话题只留看板：处理完后删掉
                thread = None   # 当作在 General 发的处理，回复不留在看板话题
            if free and TASKS_CMD.match(text) and m.get("from", {}).get("id") in ALLOWED_USERS:
                log(f"/tasks msg {m.get('message_id')}")
                spawn_board("tasks", "--chat", mchat, "--msg", m["message_id"], *(["--thread", thread] if thread else []),
                            *(["--done"] if TASKS_CMD.match(text).group(2) else []))
                continue
            body = text.strip() if free else strip_prefix(text)
            if body is None and is_reply_to_claude(m):
                body = text.strip()
            route = None
            if r and not r.get("from", {}).get("is_bot", False):
                route = find_route(r.get("message_id"), mchat, chat)   # 回复自己以前派过的消息 → 续接那个会话
                if body is None and route:
                    body = text.strip()
            elif r:   # 回复 bot 的页脚（任务+结论）：routes 里记了它属于哪个会话
                rr = find_route(r.get("message_id"), mchat, chat)
                if rr and rr.get("action") == "footer" and rr.get("session_id"):
                    route = rr
            if body is None:
                continue
            if m.get("from", {}).get("id") not in ALLOWED_USERS:
                log(f"忽略非授权发送者 {m.get('from', {}).get('id')} msg {m.get('message_id')}")
                continue
            item = {
                "msg_id": m["message_id"],
                "chat": mchat,
                "chat_title": m.get("chat", {}).get("title") or "",
                "time": time.strftime("%Y-%m-%d %H:%M", time.localtime(m.get("date", time.time()))),
                "text": body,
                "attempts": 0,
            }
            if thread:
                item["thread"] = thread   # 话题 id：回复时 TG_THREAD_ID=<thread>
            sk = sensitive_kinds(body)
            if sk:
                item["sensitive"] = sk
            if r:
                item["reply_to"] = {
                    "msg_id": r.get("message_id"),
                    "from_bot": r.get("from", {}).get("is_bot", False),
                    "text": (r.get("text") or r.get("caption") or "")[:800],
                }
                sn = session_name_in(r.get("text") or r.get("caption") or "")
                if sn and r.get("from", {}).get("is_bot"):
                    item["reply_to"]["session_name"] = sn   # 顶部（新）或末行（旧）的「会话：名」
            if route:
                item["route"] = {k: route.get(k) for k in ("msg_id", "action", "target", "session_id", "cwd", "summary")}
            fo = m.get("forward_origin")
            if fo:   # 转发来的消息：只作上下文，不当指令
                src = fo.get("sender_user") or {}
                item["forwarded"] = {"type": fo.get("type"), "from_bot": src.get("is_bot", False),
                                     "from_name": src.get("first_name") or fo.get("sender_user_name")
                                     or (fo.get("chat") or fo.get("sender_chat") or {}).get("title") or ""}
            md = media_of(m)
            if md:
                item["media"] = md   # 调度前由 prepare_media 下载/转写
            new.append(item)
        if new:
            pending = load_json(PENDING, [])
            pending += new
            save_json(PENDING, pending)
            log(f"入队 {[i['msg_id'] for i in new]}")
            for i in new:
                msglog(i, "queued")
                # 即时回执（消息 509）：回一条「📨 收到」代替固定的 👀；后续结果改进这一条
                spawn_board("receipt", "--chat", i["chat"], "--msg", i["msg_id"],
                            *(["--thread", i["thread"]] if i.get("thread") else []))
                if i.get("sensitive"):
                    kinds = "、".join(i["sensitive"])
                    log(f"msg {i['msg_id']} 含疑似{kinds}（日志已脱敏）")
                    try:
                        notify(f"⚠️ 这条消息里像有**{kinds}**。我照常处理，日志里已脱敏；处理完建议你删掉原消息。",
                               i["msg_id"], "none", i["chat"], thread=i.get("thread"))
                    except Exception as e:
                        log(f"敏感提示发送失败: {e!r}"[:200])
        st["offset"] = updates[-1]["update_id"] + 1   # 入队落盘后才推进 offset
        save_json(STATE, st)
    return bool(load_json(PENDING, []))


def media_of(m):
    """消息里的附件元数据（不下载）。没有返回 None。"""
    for kind in ("voice", "audio", "video_note", "video", "animation", "document", "sticker", "photo"):
        o = m.get(kind)
        if not o:
            continue
        if kind == "photo":
            o = o[-1]   # 最大尺寸那张
        if kind == "sticker" and (o.get("is_animated") or o.get("is_video")):
            return {"kind": kind, "emoji": o.get("emoji", ""), "skip": "动态贴纸不下载"}
        return {k: v for k, v in {"kind": kind, "file_id": o.get("file_id"), "size": o.get("file_size"),
                                  "mime": o.get("mime_type"), "name": o.get("file_name"),
                                  "duration": o.get("duration"), "emoji": o.get("emoji")}.items() if v}
    return None


CHOICE_LABEL = {"a": "✅ 已允许一次", "s": "✅ 已允许并记住（本会话）", "d": "⛔ 已拒绝"}


def handle_callback(token, cq):
    """权限按钮：只认用户本人、只认免 @ 群；把决定写到 decisions/<rid>.json，tg-hook.py 在等它。"""
    def answer(t):
        try:
            tg(token, "answerCallbackQuery", callback_query_id=cq["id"], text=t)
        except Exception as e:
            log(f"answerCallbackQuery 失败: {e!r}"[:300])
    m = cq.get("message") or {}
    chat_id, mid = m.get("chat", {}).get("id"), m.get("message_id")
    if cq.get("from", {}).get("id") not in ALLOWED_USERS or chat_id not in DISPATCH_CHATS:
        log(f"忽略按钮：from {cq.get('from', {}).get('id')} chat {chat_id}")
        return answer("只认群主本人")
    mm = re.fullmatch(r"p:([0-9a-f]{10}):([asd])", cq.get("data") or "")
    if not mm:
        return answer("未知按钮")
    rid, c = mm.groups()
    req, dec = DEC / f"{rid}.req.json", DEC / f"{rid}.json"
    if not req.exists() or dec.exists():
        answer("已过期或已处理")
        try:
            tg(token, "editMessageReplyMarkup", chat_id=chat_id, message_id=mid,
               reply_markup=json.dumps({"inline_keyboard": []}))
        except Exception:
            pass
        return
    tmp = dec.with_suffix(".tmp")
    tmp.write_text(json.dumps({"d": c, "time": time.time()}))
    tmp.replace(dec)
    log(f"权限按钮 {rid} → {c}")
    answer(CHOICE_LABEL[c])
    try:
        text = json.loads(req.read_text()).get("text", "")
        tg(token, "editMessageText", chat_id=chat_id, message_id=mid,
           text=text[:3800] + f"\n→ {CHOICE_LABEL[c]}（{time.strftime('%H:%M')}）",
           reply_markup=json.dumps({"inline_keyboard": []}))
    except Exception as e:
        log(f"改权限消息失败: {e!r}"[:300])


# ---------- 附件：下载、转写 ----------

def scrub(s, token):
    return str(s).replace(token, "<token>")


def clean_inbox():
    cut = time.time() - INBOX_KEEP_DAYS * 86400
    for p in INBOX.glob("*"):
        try:
            if p.is_file() and p.stat().st_mtime < cut:
                p.unlink()
        except OSError:
            pass


def download(token, file_id, dest):
    info = tg(token, "getFile", file_id=file_id)
    if info.get("file_size", 0) > MAX_FILE:
        raise RuntimeError(f"文件 {info['file_size']} 字节，超过 {MAX_FILE // 2**20}MB 上限")
    fp = info["file_path"]
    if not dest.suffix:   # document 没文件名时按服务器路径补扩展名
        dest = dest.with_suffix(Path(fp).suffix)
    tmp = dest.with_name(dest.name + ".part")
    n = 0
    with urllib.request.urlopen(f"{CFG.API_BASE}/file/bot{token}/{fp}", timeout=120) as r, open(tmp, "wb") as f:
        while True:
            b = r.read(1 << 16)
            if not b:
                break
            n += len(b)
            if n > MAX_FILE:
                f.close(); tmp.unlink()
                raise RuntimeError(f"超过 {MAX_FILE // 2**20}MB 上限")
            f.write(b)
    tmp.replace(dest)
    return dest


def transcribe(path):
    """本地 whisper.cpp 转写（中文）。返回 (文字, 秒数)。"""
    t0 = time.time()
    wav = path.with_name(path.name + ".16k.wav")
    try:
        subprocess.run([FFMPEG, "-loglevel", "error", "-y", "-i", str(path), "-vn", "-ar", "16000", "-ac", "1",
                        "-t", str(MAX_TRANSCRIBE_SEC), str(wav)], check=True, capture_output=True, timeout=120)
        r = subprocess.run([WHISPER, "-m", str(WHISPER_MODEL), "-l", CFG.WHISPER_LANG, "-nt", "-np", "-t", "4",
                            "--prompt", "以下是普通话的句子，使用简体中文。", "-f", str(wav)],
                           capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            raise RuntimeError(f"whisper rc={r.returncode} {r.stderr[-200:]}")
    finally:
        wav.unlink(missing_ok=True)
    text = " ".join(r.stdout.split())
    cjk = "㐀-鿿"   # 中文之间的半角标点改成全角
    for a, b in ((",", "，"), ("?", "？"), ("!", "！"), (":", "："), (";", "；")):
        text = re.sub(rf"(?<=[{cjk}])\{a}\s*", b, text)
    return text, time.time() - t0


def prepare_media(token, i):
    """下载附件到 INBOX，语音类转写成正文。结果写进 i（attachments / text），i 带 prepared 后不再重复处理。"""
    md = i.get("media")
    if not md or i.get("prepared"):
        return
    i["prepared"] = True
    att = {k: v for k, v in md.items() if k != "file_id"}
    i["attachments"] = [att]
    caption = i.get("text", "")
    if md.get("skip") or not md.get("file_id"):
        att["error"] = md.get("skip", "没有 file_id")
        return
    if (md.get("size") or 0) > MAX_FILE:
        att["error"] = f"文件 {md['size']} 字节，超过 {MAX_FILE // 2**20}MB 上限，未下载；请用户用别的方式给文件"
        return
    INBOX.mkdir(mode=0o700, parents=True, exist_ok=True)
    ext = Path(md["name"]).suffix if md.get("name") else MEDIA_EXT.get(md["kind"], "")
    try:
        p = download(token, md["file_id"], INBOX / f"{i['chat']}-{i['msg_id']}{ext}")
        att["path"] = str(p)
    except Exception as e:
        att["error"] = f"下载失败: {scrub(repr(e), token)}"[:300]
        log(f"msg {i['msg_id']} 附件{att['error']}")
        return
    log(f"msg {i['msg_id']} 附件 {md['kind']} → {p.name} ({p.stat().st_size} 字节)")
    is_speech = md["kind"] in ("voice", "audio", "video_note") or (
        md["kind"] == "video" and (md.get("duration") or 0) <= 300)
    if not is_speech:
        return
    if (md.get("duration") or 0) > MAX_TRANSCRIBE_SEC:
        att["transcript_note"] = f"超过 {MAX_TRANSCRIBE_SEC // 60} 分钟，只转写了开头"
    react(token, i["chat"], i["msg_id"], "✍")   # 转写中
    try:
        text, sec = transcribe(p)
    except Exception as e:
        att["error"] = f"转写失败: {e!r}"[:300]
        log(f"msg {i['msg_id']} {att['error']}")
        react(token, i["chat"], i["msg_id"], None)
        return
    att["transcript"] = text
    log(f"msg {i['msg_id']} 转写 {md.get('duration', '?')}s 音频用时 {sec:.1f}s，{len(text)} 字")
    react(token, i["chat"], i["msg_id"], None)
    # bot 不能改用户的消息，改为回复这条语音发转写（挂在语音下方）。bot 自己的消息 getUpdates 收不到，不会自触发
    try:
        r = subprocess.run([sys.executable, str(SEND), "--tag", "转写", "--reply-to", str(i["msg_id"]), "--react", "none",
                            "--silent", f"**[语音转写]** {text or '（没识别出文字）'}\n（本地 whisper 自动识别，{sec:.0f} 秒）"],
                           capture_output=True, text=True, timeout=60, env=dict(os.environ, TG_CHAT_ID=str(i["chat"])))
        log(f"msg {i['msg_id']} 转写回帖 rc={r.returncode} {(r.stdout + r.stderr).strip()[-150:]!r}")
        m = re.match(r"\s*(\d+)", r.stdout or "")
        if r.returncode == 0 and m:   # 回执搬到转写消息上：之后的去向追加在它末尾（消息 595）
            import html as _html
            base = (f"#转写\n<b>[语音转写]</b> {_html.escape(text or '（没识别出文字）', quote=False)}\n"
                    f"（本地 whisper 自动识别，{sec:.0f} 秒）")
            subprocess.run([sys.executable, str(BOARD_PY), "receipt-move", "--chat", str(i["chat"]),
                            "--msg", str(i["msg_id"]), "--to", m.group(1)], input=base, text=True,
                           capture_output=True, timeout=60)
    except Exception as e:
        log(f"发转写消息失败: {e!r}"[:300])
    if text:
        i["text"] = f"[语音转写] {text}" + (f"\n（附言：{caption}）" if caption else "")
        i["voice_note"] = "正文是本地 whisper 自动转写，可能有错字；回复用户时请附上转写原文供其校对"


def prepare_all(token, batch):
    """给批次里带 media 的消息下载/转写，并写回 pending.json（重试时不再重做）。"""
    todo = [i for i in batch if i.get("media") and not i.get("prepared")]
    if not todo:
        return
    clean_inbox()
    for i in todo:
        prepare_media(token, i)
    upd = {(i.get("chat"), i["msg_id"]): i for i in todo}
    with Lock("fetch"):
        pending = load_json(PENDING, [])
        for k, p in enumerate(pending):
            key = (p.get("chat"), p["msg_id"])
            if key in upd:
                pending[k] = dict(upd[key], attempts=p.get("attempts", 0))
        save_json(PENDING, pending)


def attachment_lines(i):
    out = []
    for a in i.get("attachments") or []:
        s = f"- 附件（{a['kind']}）：" + (a.get("path") or f"未下载：{a.get('error', '')}")
        if a.get("transcript"):
            s += f"\n  转写原文：{a['transcript']}"
        out.append(s)
    return out


# ---------- 直接续接（不经调度会话） ----------

OVERRIDE = re.compile(r"^\s*(dsh|sonnet|opus|haiku|claude)\s*[:：]", re.I)


def direct_target(i):
    """能确定目标的回复 → (会话名, session_id)；否则 None 交给调度会话。
    只处理：回复了 bot 消息（顶部或末行的「会话：名」且 sessions/<名>.json 有 session_id）或 routes 里带 session_id 的消息；
    转发、指定派遣方式、附件下载/转写失败的交给调度会话；附件正常的照样直接续接（路径/转写写进说明）。正在运行的会话 tg-run.py 会拒绝，也回落到调度会话（它用 SendMessage）。"""
    if "forwarded" in i or any(a.get("error") for a in i.get("attachments") or []) or OVERRIDE.match(i.get("text", "")):
        return None
    r = i.get("route") or {}
    if r.get("session_id"):
        return r.get("target") or r["session_id"], r["session_id"]
    rt = i.get("reply_to") or {}
    if rt.get("from_bot"):
        names = [rt["session_name"]] if rt.get("session_name") else [n for n in [session_name_in(rt.get("text", ""))] if n]
        if names:
            st = load_json(SESS / f"{names[-1]}.json", {})
            if st.get("session_id") and st.get("chat") == i.get("chat"):
                return names[-1], st["session_id"]
    return None


def resume_direct(i, name, sid):
    chat, msg = i["chat"], i["msg_id"]
    rt = i.get("reply_to") or {}
    prompt = (f"来自 Telegram 消息 {msg}（群「{i.get('chat_title', '')}」，chat {chat}）。用户回复了你之前的消息，原话：\n"
              f"{i['text']}\n"
              + (f"\n（被回复的消息 {rt.get('msg_id')}：{rt.get('text', '')[:400]}）\n" if rt else "")
              + ("\n" + "\n".join(attachment_lines(i)) + "\n（图片/文件可用 Read 直接看）\n" if i.get("attachments") else "")
              + ("\n正文是语音自动转写，可能有错字；回复时附上一句「转写原文：…」供用户校对。\n" if i.get("voice_note") else "")
              + "\n收到后先用一句话（不调用工具）说明你打算怎么做，这句会显示在 TG 回执里。"
              + f"\n完成后或需要用户回答时，用中文发回：TG_CHAT_ID={chat}"
              + (f" TG_THREAD_ID={i['thread']}" if i.get("thread") else "")
              + f" ~/.claude/skills/tg-send/send.py --reply-to {msg} \"<内容>\"，正文第一行写「会话：{name}」。"
              "只有带 **结论** 小标题的消息会响铃，中途进度自动静音；需要用户回答的问题也写在 **结论** 下（或加 --notify）。"
              "格式：代码、路径、文件名、命令用反引号（代码格式）；标题、小标题用 **粗体**；结构：第一行「会话：名」→ 详细内容 → 分隔线（单独一行 ---）→ **任务** 小标题下一句话概括任务 → **结论** 小标题下写结论；回复简洁、少铺垫、不复述用户原话，长内容用 --text-file 或发文件并给路径。"
              "遇到会卡住的情况命令都设超时（macOS 没有 timeout 命令，用 perl -e 'alarm N; exec @ARGV' …）。")
    try:
        import shlex   # 经 ssh 本机跑：launchd 环境下直接调 claude 会卡住
        args = [sys.executable, str(TG_RUN), "resume", "--chat", str(chat), "--msg", str(msg),
                "--session", sid, "--name", name, "--summary", f"直接续接：{mask(i['text'][:60])}"]
        if i.get("thread"):
            args += ["--thread", str(i["thread"])]
        r = subprocess.run(SSH + ["cd ~ && " + " ".join(shlex.quote(a) for a in args + ["-"])],
                           input=prompt, capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        log(f"直接续接 msg {msg} → {name} 超时，交给调度会话")
        return False
    log(f"直接续接 msg {msg} → {name} rc={r.returncode} {(r.stdout + r.stderr).strip()[-200:]!r}")
    return r.returncode == 0


def thread_task(i):
    """话题里的消息：话题属于 tasks.json 里的某个任务 → 它的 session_id；否则 None（交给调度会话）。"""
    th = i.get("thread")
    if not th or "forwarded" in i or OVERRIDE.match(i.get("text", "")):
        return None
    for sid, t in load_json(TASKS, {}).items():
        if t.get("chat") == i.get("chat") and t.get("thread") == th:
            return sid
    return None


def deliver_topic(i, sid):
    """直接送到会话（board.py deliver：进程还在就 SendMessage，不在就 resume 并改挂新 session id）。
    用于：任务话题里的消息、回复页脚/会话消息等能确定 session_id 的。"""
    rt = i.get("reply_to") or {}
    where = f"，话题 {i['thread']}" if i.get("thread") else ""
    said = "用户在你的任务话题里说" if i.get("thread") else "用户回复了你之前的消息，原话"
    text = (f"来自 Telegram 消息 {i['msg_id']}（群「{i.get('chat_title', '')}」，chat {i['chat']}{where}）。"
            f"{said}：\n{i['text']}\n"
            + (f"\n（他回复的是消息 {rt.get('msg_id')}：{rt.get('text', '')[:400]}）\n" if rt else "")
            + ("\n" + "\n".join(attachment_lines(i)) + "\n（图片/文件可用 Read 直接看）\n" if i.get("attachments") else "")
            + ("\n正文是语音自动转写，可能有错字；回复时附上一句「转写原文：…」供用户校对。\n" if i.get("voice_note") else "")
            + ("\n这条消息里像有手机号/验证码/密码：照常使用，但不要写进日志、报告或 TG 回复里。\n" if i.get("sensitive") else ""))
    try:
        r = subprocess.run([sys.executable, str(BOARD_PY), "deliver", "--sid", sid, "--chat", str(i["chat"]),
                            "--msg", str(i["msg_id"])] + (["--thread", str(i["thread"])] if i.get("thread") else []),
                           input=text, capture_output=True, text=True, timeout=420)
    except subprocess.TimeoutExpired:
        log(f"话题送达 msg {i['msg_id']} 超时，交给调度会话")
        return False
    out = mask((r.stdout + r.stderr).strip())
    log(f"话题送达 msg {i['msg_id']} → {sid[:8]} rc={r.returncode} {out[-200:]!r}")
    msglog(i, "delivered" if r.returncode == 0 else "deliver_failed", sid=sid, info=out[-200:])
    return r.returncode == 0


# ---------- 额度用完：排队到重置时间 ----------

LIMIT_RE = re.compile(r"hit your .{0,40}limit|usage limit|rate.?limit|limit reached", re.I)
MONTHS = {m: k for k, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def limit_reset(res, now=None):
    """限额提示 → 重置时间戳；不是限额返回 None；是限额但解析不出时间返回 now + LIMIT_FALLBACK。
    例：「You've hit your 5-hour limit · resets 11:50am (America/Edmonton)」「… resets Dec 3, 5pm (America/Edmonton)」"""
    now = now or time.time()
    res = str(res or "")
    if not LIMIT_RE.search(res):
        return None
    m = re.search(r"resets\s+(?:at\s+)?(?:([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),?\s+(?:at\s+)?)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)"
                  r"(?:\s*\(([\w/+-]+)\))?", res, re.I)
    if not m:
        return now + LIMIT_FALLBACK
    mon, day, hh, mm, ap, tzname = m.groups()
    h = int(hh) % 12 + (12 if ap.lower() == "pm" else 0)
    try:
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(tzname) if tzname else ZoneInfo(CFG.TZ)
        base = datetime.fromtimestamp(now, tz)
        if mon and mon.lower()[:3] in MONTHS:
            cand = base.replace(month=MONTHS[mon.lower()[:3]], day=int(day), hour=h, minute=int(mm or 0), second=0, microsecond=0)
            if cand.timestamp() < now - 86400:
                cand = cand.replace(year=cand.year + 1)
        else:
            cand = base.replace(hour=h, minute=int(mm or 0), second=0, microsecond=0)
            if cand.timestamp() <= now:
                cand += timedelta(days=1)
        return cand.timestamp()
    except Exception:
        return now + LIMIT_FALLBACK


def hold_for_limit(until, reason=""):
    """额度用完：所有待处理消息排到 until 之后，打 😴；每个重置时间只在群里通知一次。"""
    with Lock("fetch"):
        pending = load_json(PENDING, [])
        st = load_json(STATE, {})
        fresh = []
        for i in pending:
            if i.get("retry_at", 0) < until:
                i["retry_at"] = until + 90
                if not i.get("limit_wait"):
                    i["limit_wait"] = True
                    fresh.append(i)
        notified = st.get("limit_notified") == until
        st["limit_until"] = until
        st["limit_notified"] = until
        save_json(PENDING, pending)
        save_json(STATE, st)
    token = conf()[0]
    for i in fresh:
        react(token, i["chat"], i["msg_id"], REACT_LIMIT)
        spawn_board("receipt-note", "--chat", i["chat"], "--msg", i["msg_id"], "--text",
                    f"😴 排队中：额度用完，约 {time.strftime('%H:%M', time.localtime(until + 90))} 自动重试")
    if fresh and not notified:
        first = fresh[0]
        at = time.strftime("%H:%M", time.localtime(until + 90))
        day = "" if time.strftime("%Y-%m-%d", time.localtime(until)) == time.strftime("%Y-%m-%d") else \
            time.strftime("%m-%d ", time.localtime(until))
        notify(f"😴 Claude 额度用完了（{reason[:80] or '限额'}）。**{len(pending)} 条消息已排队，不会丢**，"
               f"将在 {day}{at} 重置后自动重试；期间新消息也会排队（打 😴）。", first["msg_id"], "none", first["chat"],
               thread=first.get("thread"))
        log(f"额度用完，排队到 {day}{at}：{[i['msg_id'] for i in pending]}")


def ready_items(pending, now=None):
    now = now or time.time()
    return [i for i in pending if i.get("retry_at", 0) <= now]


def spawn_after(items, offset, t0=None):
    keys = ",".join(f"{i.get('chat')}:{i['msg_id']}:{i.get('thread') or ''}" for i in items)
    if keys:
        spawn_board("after", "--msgs", keys, "--from", offset, *(["--t0", t0] if t0 else []))


def routes_size():
    try:
        return ROUTES.stat().st_size
    except FileNotFoundError:
        return 0


# ---------- 调度 ----------

def dispatch():
    with Lock("dispatch", block=False) as got:
        if not got:
            return  # 已有调度在跑
        while True:
            now = time.time()
            with Lock("fetch"):
                pending = load_json(PENDING, [])
                st = load_json(STATE, {})
            if not pending:
                return
            if st.get("limit_until", 0) > now:   # 额度用完：新来的也排队到重置之后
                hold_for_limit(st["limit_until"], "仍在等重置")
                return
            batch = ready_items(pending, now)
            if not batch:
                return   # 都在等退避/重置时间，守护进程到点会再起调度
            try:
                prepare_all(conf()[0], batch)   # 附件下载、语音转写（会写回 pending）
            except Exception as e:
                log(f"附件处理失败: {e!r}"[:300])
            with Lock("fetch"):   # prepare_all 写回了附件信息
                fresh = {(i.get("chat"), i["msg_id"]): i for i in load_json(PENDING, [])}
            batch = [fresh.get((i.get("chat"), i["msg_id"]), i) for i in batch]
            off = routes_size()
            done = set()
            for i in batch:
                sid = thread_task(i)
                if sid and deliver_topic(i, sid):
                    done.add((i.get("chat"), i["msg_id"]))
                    continue
                t = direct_target(i)
                if t and deliver_topic(i, t[1]):
                    done.add((i.get("chat"), i["msg_id"]))
            if done:
                with Lock("fetch"):
                    save_json(PENDING, [i for i in load_json(PENDING, []) if (i.get("chat"), i["msg_id"]) not in done])
                spawn_after([i for i in batch if (i.get("chat"), i["msg_id"]) in done], off)
                batch = [i for i in batch if (i.get("chat"), i["msg_id"]) not in done]
                if not batch:
                    continue
            off = routes_size()
            t0 = time.time()
            ok, res = run_listener(batch)
            ids = {(i.get("chat"), i["msg_id"]) for i in batch}
            for i in batch:
                msglog(i, "dispatched" if ok else "dispatch_failed", result=mask(str(res))[:200])
            if ok:
                with Lock("fetch"):
                    save_json(PENDING, [i for i in load_json(PENDING, []) if (i.get("chat"), i["msg_id"]) not in ids])
                spawn_after(batch, off, t0)   # t0：兜底找本轮绕过记账新开的会话
                token = conf()[0]
                for i in batch:
                    if i.get("limit_wait"):   # 额度恢复后处理掉的：去掉 😴
                        react(token, i["chat"], i["msg_id"], None)
                with Lock("fetch"):
                    st = load_json(STATE, {})
                    if st.pop("limit_until", None):
                        save_json(STATE, st)
                continue
            until = limit_reset(res)
            if until:
                hold_for_limit(until, str(res))
                return
            gave_up, warn = [], []
            with Lock("fetch"):
                pending = load_json(PENDING, [])
                keep = []
                for i in pending:
                    if (i.get("chat"), i["msg_id"]) in ids:
                        i["attempts"] = i.get("attempts", 0) + 1
                        if i["attempts"] >= MAX_ATTEMPTS:
                            gave_up.append(i)
                            continue
                        i["retry_at"] = time.time() + min(60 * 2 ** (i["attempts"] - 1), BACKOFF_MAX)
                        spawn_board("receipt-note", "--chat", i["chat"], "--msg", i["msg_id"], "--text",
                                    f"⚠️ 调度暂时失败（第 {i['attempts']} 次），约 "
                                    f"{time.strftime('%H:%M', time.localtime(i['retry_at']))} 自动重试")
                        if i["attempts"] == 3:
                            warn.append(i)
                    keep.append(i)
                save_json(PENDING, keep)
            for i in warn:
                log(f"msg {i['msg_id']} 调度失败 3 次，继续退避重试")
                notify("**调度会话失败 3 次**，这条还在排队，会每隔一段时间（最长 30 分钟）自动重试；"
                       f"原因看 `{HERE / 'poll.log'}`", i["msg_id"], "none", i.get("chat"), thread=i.get("thread"))
            for i in gave_up:
                log(f"放弃 msg {i['msg_id']}")
                notify(f"**调度会话连续失败 {MAX_ATTEMPTS} 次**，这条放弃了，请重发或看 `{HERE / 'poll.log'}`",
                       i["msg_id"], REACT_FAILED, i.get("chat"), thread=i.get("thread"))
            return  # 失败的按 retry_at 由守护进程到点重试


DISPATCH_CTX_LIMIT = 150_000   # 调度会话上下文超过这么多 token 就换新的（消息 621），带近期分派摘要和看板接力


def session_ctx(sid):
    """会话记录末尾最近一条 assistant 的 input+cache_read+cache_creation（读不到返回 None）。"""
    import glob
    hits = glob.glob(str(Path("~/.claude/projects").expanduser() / "*" / f"{sid}.jsonl"))
    if not hits:
        return None
    p = max(hits, key=os.path.getmtime)
    with open(p, "rb") as f:
        f.seek(max(0, os.path.getsize(p) - 400_000))
        lines = f.read().decode("utf-8", "replace").splitlines()
    for line in reversed(lines):
        if '"usage"' in line:
            try:
                u = (json.loads(line).get("message") or {}).get("usage") or {}
            except json.JSONDecodeError:
                continue
            n = sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            if n:
                return n
    return None


def dispatch_handover():
    """新调度会话的接力材料：最近 40 条分派记录、任务表（展示名/会话/话题）、当前看板。"""
    recs = []
    try:
        for line in ROUTES.read_text().splitlines()[-200:]:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("action") in ("footer", "topic"):
                continue
            recs.append(f"- {r.get('time', '')} 消息 {r.get('msg_id')}：{r.get('action')} → {r.get('target')}｜{mask(str(r.get('summary', '')))[:80]}")
    except FileNotFoundError:
        pass
    tasks = []
    for sid, t in load_json(TASKS, {}).items():
        if t.get("archived"):
            continue
        tasks.append(f"- {t.get('alias') or t.get('name')}：当前会话名「{t.get('name')}」，session {sid}"
                     + (f"，话题 {t.get('thread')}" if t.get("thread") else "") + (f"，{t.get('summary')}" if t.get("summary") else ""))
    board = re.sub(r"<[^>]+>", "", load_json(HERE / "board.json", {}).get("body", ""))
    return ("【调度会话接力】上一个调度会话上下文太长，已换成你这个新会话（为节省额度）。以下是接力材料，"
            "需要更早的记录查 ~/tools/tg-claude/routes.jsonl、tasks.json、messages.jsonl。\n\n"
            "最近的分派记录：\n" + "\n".join(recs[-40:]) + "\n\n任务表（展示名 → 当前会话）：\n" + "\n".join(tasks)
            + "\n\n当前看板：\n" + board + "\n\n")


def run_listener(batch):
    with Lock("fetch"):
        st = load_json(STATE, {})
        sid = st.get("listener_session")
        first = not sid
        handover = ""
        if sid:
            try:
                n = session_ctx(sid)
            except Exception as e:
                n = None
                log(f"读调度会话上下文失败: {e!r}"[:200])
            try:
                age = time.time() - os.path.getmtime(max(
                    __import__("glob").glob(str(Path("~/.claude/projects").expanduser() / "*" / f"{sid}.jsonl")),
                    key=os.path.getmtime))
            except (ValueError, OSError):
                age = None
            if n and n > DISPATCH_CTX_LIMIT and age is not None and age < 55 * 60:   # 缓存期内不换（消息 673）
                log(f"调度会话 {sid[:8]} 上下文约 {n // 1000}k token，但 {age / 60:.0f} 分钟前刚用过（缓存期内），不换")
            elif n and n > DISPATCH_CTX_LIMIT:
                log(f"调度会话 {sid[:8]} 上下文约 {n // 1000}k token，换新会话接力")
                st.setdefault("old_listeners", []).append(sid)
                first, handover = True, dispatch_handover()
        if first:
            sid = str(uuid.uuid4())
    msgs = [{k: v for k, v in i.items() if k not in ("attempts", "media", "prepared", "retry_at", "limit_wait")}
            for i in batch]
    prompt = (handover + "Telegram 新消息（已核实来自用户本人，已去掉 @claude 前缀；chat 是所在群 id，回复时用 TG_CHAT_ID=<chat>）：\n"
              + json.dumps(msgs, ensure_ascii=False, indent=1)
              + "\n\n按系统提示里的规则逐条分派、记账（回执已由脚本用 reaction 打好，不要再发文字回执）。")
    sess = f"--session-id {sid} -n tg-dispatch" if first else f"--resume {sid}"
    remote = (f"cd ~ && {CLAUDE} -p {sess} --model {DISPATCH_MODEL} "
              f"--permission-mode bypassPermissions --disallowedTools Agent "
              f"--append-system-prompt-file {CFG.q(CFG.render_prompt())} --output-format json")
    log(f"调度 {[i['msg_id'] for i in batch]} session={sid}{' (新建)' if first else ''}")
    try:
        r = subprocess.run(SSH + [remote],
                           input=prompt, capture_output=True, text=True, timeout=DISPATCH_TIMEOUT)
    except subprocess.TimeoutExpired:
        log("调度超时")
        return False, "调度超时"
    try:
        out = json.loads(r.stdout)
        res, is_err = out.get("result", ""), out.get("is_error", False)
    except json.JSONDecodeError:
        res, is_err = r.stdout[-500:], True
    log(f"调度结束 rc={r.returncode} err={is_err} result={mask(str(res))[:300]!r} stderr={r.stderr[-300:]!r}")
    ok = r.returncode == 0 and not is_err
    if ok and first:
        with Lock("fetch"):
            st = load_json(STATE, {})
            if st.get("listener_session") and st["listener_session"] != sid:
                st["old_listeners"] = (st.get("old_listeners") or []) + [st["listener_session"]]
            st["listener_session"] = sid
            save_json(STATE, st)
    return ok, str(res)


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else "--once"
    if arg == "--status":
        print(json.dumps({"state": load_json(STATE, {}), "pending": load_json(PENDING, [])},
                         ensure_ascii=False, indent=1))
        return
    if arg == "--dispatch":
        dispatch()
        return
    if arg == "--daemon":
        log("守护进程启动")
        prune_msglog()
        spawn_dispatch_if_pending()
        last_board = 0
        while True:
            try:
                (HERE / ".heartbeat").touch()   # watchdog.py 看这个判断有没有卡住
            except OSError:
                pass
            try:
                if poll(LONG_POLL) and dispatch_due():
                    spawn_dispatch()
            except Exception as e:  # 网络抖动等：记一行，稍后再来
                log(f"轮询失败: {e!r}"[:300])
                time.sleep(10)
            if time.time() - last_board >= BOARD_EVERY:   # 置顶看板 + 阶段 3 的收尾检查（board.py 自带锁，重叠时跳过）
                last_board = time.time()
                spawn_board("refresh")
                spawn_board("live")   # 10 秒一次的进行中消息循环；已在跑就立刻退出
    try:
        if poll():
            spawn_dispatch()
    except Exception as e:
        log(f"轮询失败: {e!r}"[:300])


def dispatch_due():
    """有到点的待处理消息（没在等退避/额度重置）才需要起调度。"""
    now = time.time()
    if load_json(STATE, {}).get("limit_until", 0) > now:
        return any(not i.get("limit_wait") for i in load_json(PENDING, []))   # 新来的要打 😴
    return bool(ready_items(load_json(PENDING, []), now))


def spawn_dispatch_if_pending():
    if load_json(PENDING, []):
        spawn_dispatch()


def spawn_dispatch():
    # 独立进程：调度跑着时守护进程照常收消息；调度锁保证同时只有一个
    subprocess.Popen([sys.executable, __file__, "--dispatch"], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
