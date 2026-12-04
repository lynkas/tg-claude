#!/usr/bin/env python3
"""TG 任务看板、接单回执、/tasks 按钮、话题、自动收尾（由 poll.py 以子进程调用，出错不影响 poll.py 主循环）。只用标准库。

  board.py refresh                         刷新置顶看板（内容不变不编辑）；话题状态图标；blocked 提醒；空闲自动 stop；每日清单
  board.py after --msgs C:M,C:M --from N   调度/续接后：读 routes.jsonl 第 N 字节之后的新记录 → 解析 session_id、
                                           记 tasks.json、（开话题时）建话题、发「已接单」回执
  board.py tasks --chat C --msg M [--thread T]   回复 /tasks：看板 + 每个任务一个按钮
  board.py cb '<callback_query JSON>'      看板按钮：i 详情 / n 催进度 / s 停止(要确认) / r 重新唤起
  board.py deliver --sid S --chat C --msg M [--thread T] -   话题里的消息直接送达会话（stdin 是说明），失败非 0

开关（改完不用重启，下次调用就生效）：TOPICS、AUTOSTOP_MIN、BLOCKED_REMIND_MIN、DAILY_HOUR。
离线测试：TG_DRY=1 时不调 Telegram（调用写进 dry.log，返回假结果），TG_AGENTS_JSON=<文件> 代替 `claude agents --json --all`。
"""
import fcntl, glob, html, json, os, re, subprocess, sys, time, urllib.parse, urllib.request
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tgconf as CFG
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import footer   # 页脚（任务+结论只留最新一份在底部）、看板话题清理
except Exception:   # 缺了也不影响看板本身
    footer = None

os.environ["TZ"] = CFG.TZ
time.tzset()
CODE = CFG.CODE_DIR
HERE = CFG.STATE_DIR
LOG = HERE / "poll.log"
TASKS = HERE / "tasks.json"          # session_id → 任务（名字、群、原消息、话题、状态）
BOARD = HERE / "board.json"          # 看板消息 id、上次内容、提醒/清单状态
ROUTES = HERE / "routes.jsonl"
SESS = HERE / "sessions"
TG_RUN = CODE / "tg-run.py"
ENV_FILE = CFG.ENV_FILE
CLAUDE = CFG.CLAUDE
PROJECTS = CFG.PROJECTS
SSH = CFG.SHELL   # ["/bin/sh","-c"] 或 ssh 回本机（见 tgconf.shell）
ALLOWED_USERS = CFG.ALLOWED_USERS
CHATS = CFG.DISPATCH_CHATS
BOARD_CHAT = CFG.MAIN_CHAT

TOPICS = True                # 阶段 2：新任务建话题
AUTOSTOP_MIN = 30            # 阶段 3：TG 任务 done、最后一次发 TG 带「结论」、空闲超过这么多分钟 → 自动 stop（0 关闭；只停不删）
BLOCKED_REMIND_MIN = 10      # 阶段 3：blocked 超过这么多分钟提醒一次（0 关闭）
DAILY_HOUR = 9               # 阶段 3：每天这个钟点后发一次清理清单（-1 关闭）
BOARD_TOPIC = CFG.BOARD_TOPIC   # 看板放在专用话题里（只有这一条消息）；None = 放 General
DONE_SHOW_H = 24             # /tasks done 只列这么多小时内完成/停止的
HIDE_KINDS = ("done", "stopped")   # 默认看板不列这些（消息 522），只显示个数；/tasks done 或按钮「查看已完成」再看
DRY = os.environ.get("TG_DRY") == "1"

ICON = {"run": "🏃", "idle": "💤", "wait": "🙋", "failed": "⚠️", "done": "✅", "stopped": "⏹", "?": "❔"}
LABEL = {"run": "运行中", "idle": "待命", "wait": "等你/卡住", "failed": "出错", "done": "已完成", "stopped": "已停止",
         "?": "未知"}


def sh(args, input=None, timeout=60):
    """经 ssh 本机执行（launchd 环境下直接跑 claude 会卡住，和调度会话同样绕开）。返回 CompletedProcess。"""
    import shlex
    remote = "cd ~ && " + " ".join(shlex.quote(str(a)) for a in args)
    return subprocess.run(SSH + [remote], input=input if input is not None else "", capture_output=True, text=True,
                          timeout=timeout)


def log(msg):
    with open(LOG, "a") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + "[board] " + msg + "\n")


def load_json(p, default):
    try:
        return json.loads(p.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(p, obj):
    tmp = p.with_name(p.name + f".{os.getpid()}.tmp")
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


_tok = None


def token():
    global _tok
    if _tok is None:
        _tok = CFG.read_env().get("TG_BOT_TOKEN")
    return _tok


def scrub(s):
    s = str(s)
    return s.replace(_tok, "<token>") if _tok else s


def api(method, **fields):
    data = {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)
            for k, v in fields.items() if v is not None}
    if DRY:
        with open(HERE / "dry.log", "a") as f:
            f.write(json.dumps({"method": method, **data}, ensure_ascii=False) + "\n")
        if method in ("sendMessage",):
            return {"message_id": int(time.time() * 1000) % 10**6}
        if method == "getForumTopicIconStickers":
            return [{"emoji": e, "custom_emoji_id": f"id-{e}"} for e in ("⚡️", "❓", "💬", "❗️", "✅")]
        if method == "createForumTopic":
            return {"message_thread_id": 9000 + int(time.time()) % 1000, "name": data.get("name")}
        return True
    req = urllib.request.Request(f"{CFG.API_BASE}/bot{token()}/{method}",
                                 data=urllib.parse.urlencode(data).encode())
    for attempt in (1, 2):   # 网络瞬断（Connection reset）重试一次
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                d = json.load(r)
            break
        except urllib.error.HTTPError as e:
            d = json.load(e)
            break
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            if attempt == 2:
                raise
            time.sleep(3)
    if not d.get("ok"):
        raise RuntimeError(f"{method}: {d.get('description')}")
    if footer and method.startswith("send"):
        footer.note_sent(fields.get("chat_id"), d["result"])   # 落在看板话题里的到点删
    return d["result"]


def fcall(method, fields):
    """给 footer.py 用的调用形式。"""
    return api(method, **fields)


def bump_footer(chat, result):
    if footer and isinstance(result, dict):
        th = result.get("message_thread_id") if result.get("is_topic_message") else None
        footer.bump(chat, th, fcall, None)


def esc(s):
    return html.escape(str(s or ""), quote=False)


def dur(sec):
    m = int(sec // 60)
    return f"{m} 分钟" if m < 120 else f"{m // 60} 小时" if m < 2880 else f"{m // 1440} 天"


def hm(ts):
    return time.strftime("%H:%M", time.localtime(ts)) if ts else "?"


def msg_link(chat, mid, thread=None):
    c = str(chat).removeprefix("-100")
    return f"https://t.me/c/{c}/{thread}/{mid}" if thread else f"https://t.me/c/{c}/{mid}"


def topic_link(chat, thread):
    return f"https://t.me/c/{str(chat).removeprefix('-100')}/{thread}"


# ---------- 敏感信息 ----------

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


# ---------- 会话 ----------

_last_agents = None


def agents():
    global _last_agents
    f = os.environ.get("TG_AGENTS_JSON")
    if f:
        return json.loads(Path(f).read_text())
    r = sh([CLAUDE, "agents", "--json", "--all"], timeout=40)
    try:
        _last_agents = json.loads(r.stdout)
        return _last_agents
    except json.JSONDecodeError:
        raise RuntimeError(f"claude agents 输出不是 JSON rc={r.returncode} {r.stderr[-200:]!r}")


def classify(a):
    st, s = a.get("state"), a.get("status")
    if s == "waiting":   # 进程在等权限确认/用户输入（waitingFor 字段）
        return "wait"
    if st == "working":
        return "run" if s == "busy" else "idle"
    if st == "blocked":
        return "wait"
    if st == "done":
        return "done"
    if st == "stopped":
        return "stopped"
    if st == "failed":
        return "failed"
    return "?"


def running(a):
    """进程还在（不论 working/done/blocked）→ 用 SendMessage 送达，能唤醒且不分叉；进程不在才 resume。
    （claude --bg --resume 会分叉出新的 session id，2026-12-01 实测）"""
    return bool(a.get("pid"))


def transcript(sid):
    hits = glob.glob(str(PROJECTS / "*" / f"{sid}.jsonl"))
    return max(hits, key=os.path.getmtime) if hits else None


def last_activity(a):
    p = transcript(a.get("sessionId", ""))
    if p:
        return os.path.getmtime(p)
    return (a.get("startedAt") or 0) / 1000


def last_text(sid, n=800):
    """transcript 里最后一段 assistant 文字。"""
    p = transcript(sid)
    if not p:
        return ""
    with open(p, "rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - 400_000))
        lines = f.read().decode("utf-8", "replace").splitlines()
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        c = (e.get("message") or {}).get("content")
        if e.get("type") == "assistant" and isinstance(c, list):
            t = "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text").strip()
            if t:
                return t[-n:]
    return ""


def reported_conclusion(sid):
    """最近一次发 TG（send.py）的内容里有没有「结论」——自动 stop 的前提（还在中途汇报的不停）。"""
    p = transcript(sid)
    if not p:
        return False
    with open(p, "rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - 600_000))
        lines = f.read().decode("utf-8", "replace").splitlines()
    for line in reversed(lines):
        if "send.py" not in line and "tg-send" not in line:
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        c = (e.get("message") or {}).get("content")
        if e.get("type") != "assistant" or not isinstance(c, list):
            continue
        for b in c:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                cmd = json.dumps(b.get("input", {}), ensure_ascii=False)
                if "send.py" not in cmd and "tg-send" not in cmd:
                    continue
                if "结论" in cmd:
                    return True
                m = re.search(r"--text-file[= ]+(\S+)", (b.get("input") or {}).get("command", ""))
                if m:
                    try:
                        return "结论" in Path(m.group(1).strip("'\"")).expanduser().read_text()
                    except Exception:
                        return False
                return False
    return False


def find_agent(ags, key):
    hits = [a for a in ags if key and key in (a.get("id"), a.get("sessionId"), a.get("name"))]
    return max(hits, key=lambda a: a.get("startedAt") or 0) if hits else None


def resolve(ags, rec):
    """routes 记录 → agent。session_id > 名字完全相同 > 目标里的短 id > 目标里包含的会话名（取最长）。"""
    if rec.get("session_id"):
        a = find_agent(ags, rec["session_id"])
        if a:
            return a
    tgt = str(rec.get("target") or "")
    a = find_agent(ags, tgt.strip())
    if a:
        return a
    for h in re.findall(r"\b([0-9a-f]{6,8})\b", tgt):
        hits = [x for x in ags if (x.get("id") or "").startswith(h) or (x.get("sessionId") or "").startswith(h)]
        if len(hits) == 1:
            return hits[0]
    named = [x for x in ags if x.get("name") and len(x["name"]) >= 4 and x["name"] in tgt]
    return max(named, key=lambda x: (len(x["name"]), x.get("startedAt") or 0)) if named else None


def routes_since(offset):
    try:
        with open(ROUTES, "rb") as f:
            f.seek(offset)
            data = f.read().decode("utf-8", "replace")
    except FileNotFoundError:
        return []
    out = []
    for line in data.splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


def all_routes():
    return routes_since(0)


def append_route(rec):
    with open(ROUTES, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


# ---------- tasks.json ----------

def tasks_update(fn):
    with Lock("tasks"):
        t = load_json(TASKS, {})
        r = fn(t)
        save_json(TASKS, t)
        return r


def task_by_thread(chat, thread):
    for sid, t in load_json(TASKS, {}).items():
        if t.get("chat") == chat and t.get("thread") == thread:
            return sid, t
    return None, None


def task_by_msg(chat, mid):
    for sid, t in load_json(TASKS, {}).items():
        if t.get("chat") == chat and (t.get("msg_id") == mid or mid in (t.get("msgs") or [])):
            return sid, t
    return None, None


# ---------- 发送 ----------

def send(chat, text, reply_to=None, thread=None, markup=None, silent=True, parse="HTML"):
    f = {"chat_id": chat, "text": text[:4000], "link_preview_options": {"is_disabled": True}}
    if parse:
        f["parse_mode"] = parse
    if thread:
        f["message_thread_id"] = thread
    if reply_to:
        f["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    if markup:
        f["reply_markup"] = markup
    if silent:
        f["disable_notification"] = "true"
    try:
        r = api("sendMessage", **f)
        bump_footer(chat, r)
        return r
    except RuntimeError as e:
        if "thread not found" in str(e).lower() and thread:   # 话题被删了：改发 General
            f.pop("message_thread_id")
            return api("sendMessage", **f)
        if parse and "parse" in str(e).lower():
            f.pop("parse_mode")
            f["text"] = re.sub(r"<[^>]+>", "", text)[:4000]
            return api("sendMessage", **f)
        raise


def react(chat, mid, emoji):
    if chat in CHATS:   # 新群不打 reaction（消息 517）
        return
    try:
        api("setMessageReaction", chat_id=chat, message_id=mid, reaction=[{"type": "emoji", "emoji": emoji}])
    except Exception as e:
        log(f"reaction {emoji} msg {mid} 失败 {scrub(e)}"[:300])


# ---------- 话题 ----------

ICON_TAIL = re.compile(r"\s*(🏃|💤|🙋|⚠️|✅|⏹|❔|🧪)\s*$")


TGNUM = re.compile(r"[（(\[]?\btg-\d+\b[）)\]]?[\s:：,，、-]*", re.I)


def readable(text, fallback="任务"):
    """给人看的标题：去掉 tg-数字 编号（消息 538），没剩内容就用 fallback。"""
    s = TGNUM.sub("", re.sub(r"\s+", " ", text or "")).strip(" -—:：,，、")
    return s or fallback


def topic_name(summary, kind=None):
    """新话题的名字（状态用话题图标表示，名字里不再带状态 emoji，也不带 tg-数字）。"""
    s = ICON_TAIL.sub("", readable(summary))
    return s[:60] or "任务"


def task_title(x, n=40):
    """看板/按钮上的标题：优先任务摘要；没有摘要就用会话名（tg-数字 换成目录名）。"""
    a = x["a"]
    if (x.get("t") or {}).get("alias"):   # 稳定展示名（用户熟悉的叫法），会话被 resume 改名也不变（消息 554）
        s = x["t"]["alias"]
        return s[:n] + ("…" if len(s) > n else "")
    s = readable(x.get("summary") or "", "")
    if not s:
        nm = a.get("name") or ""
        s = readable(nm, "") or Path(a.get("cwd") or "").name or a.get("id")
    return s[:n] + ("…" if len(s) > n else "")


# 话题图标（官方 getForumTopicIconStickers 里有的）：状态只换图标、不改名字；完成/停止/关闭统一 ✅（消息 484）
ICON_EMOJI = {"got": "👀", "run": "⚡", "wait": "❓", "idle": "💬", "failed": "❗", "done": "✅", "stopped": "✅", "?": "💬"}


def icon_id(kind):
    st = load_json(BOARD, {})
    ids = st.get("icon_ids")
    if not ids:
        ids = {}
        for x in api("getForumTopicIconStickers"):
            e = (x.get("emoji") or "").replace("\ufe0f", "")
            if e and x.get("custom_emoji_id"):
                ids.setdefault(e, x["custom_emoji_id"])
        st = load_json(BOARD, {})
        st["icon_ids"] = ids
        save_json(BOARD, st)
    return ids.get(ICON_EMOJI.get(kind, "💬"))


def create_topic(chat, name, sid, summary):
    kw = {}
    try:
        kw["icon_custom_emoji_id"] = icon_id("run")
    except Exception as e:
        log(f"取话题图标失败 {scrub(e)!r}"[:200])
    r = api("createForumTopic", chat_id=chat, name=topic_name(summary or name, None), **kw)
    return r["message_thread_id"]


def set_topic_icon(t, kind):
    if t.get("closed"):
        kind = "done"
    if not t.get("thread"):
        return
    if ICON_EMOJI.get(t.get("topic_kind")) == ICON_EMOJI.get(kind):   # 图标相同（done/stopped、idle/?）不用改
        t["topic_kind"] = kind
        return
    try:
        api("editForumTopic", chat_id=t["chat"], message_thread_id=t["thread"], icon_custom_emoji_id=icon_id(kind))
        if kind in ("done", "stopped") and not t.get("closed"):
            pass   # 关话题在 autostop 里做（真正收尾时）
        t["topic_kind"] = kind
    except Exception as e:
        msg = str(e).lower()
        if "not modified" in msg or "not_modified" in msg:   # Telegram 回 TOPIC_NOT_MODIFIED：已经是这个图标
            t["topic_kind"] = kind
            return
        log(f"改话题图标失败 {t.get('name')} {scrub(e)}"[:300])


# ---------- 即时回执（消息 509：替代固定的 👀 reaction） ----------

RECEIPTS = HERE / "receipts.json"    # "chat:msg" → 回执消息 id；后续送达结果、接单回执都改进这一条
# 消息 1624：不再发「📨 收到/已交给/已接单」确认消息。收到时只把话题图标改成 👀（之后看板刷新改成 ⚡ 等），
# 回执只记在 receipts.json（mid=None，lazy）；会话真正的第一句输出出来时才发一条静音、不回复的消息。
# 语音的转写消息本来就在，回执照旧追加在它末尾（编辑，不通知）。改回 False 恢复旧行为。
QUIET_RECEIPT = True


def receipt_get(chat, msg):
    return load_json(RECEIPTS, {}).get(f"{chat}:{msg}")


def receipt_set(chat, msg, mid, base=None, lazy_thread=None):
    with Lock("receipts"):
        d = load_json(RECEIPTS, {})
        if mid is None and lazy_thread is None:
            d.pop(f"{chat}:{msg}", None)
        elif mid is None:   # lazy：不发消息，只记账（thread 0 = General）
            d[f"{chat}:{msg}"] = {"mid": None, "lazy": True, "thread": lazy_thread or None, "t": time.time(), "text": ""}
        else:
            d[f"{chat}:{msg}"] = {"mid": mid, "t": time.time(), **({"base": base} if base else {})}
        cut = time.time() - 3 * 86400
        save_json(RECEIPTS, {k: v for k, v in d.items() if v.get("t", 0) > cut})


def cmd_receipt(chat, msg, thread):
    """poll.py 入队时立刻调用：回一条「📨 收到」（静默）。QUIET_RECEIPT 时不发消息，只把所在任务话题的图标改成 👀。"""
    if QUIET_RECEIPT:
        receipt_set(chat, msg, None, lazy_thread=thread or 0)
        if thread:
            sid, t = task_by_thread(chat, thread)
            if sid:
                t = dict(t, closed=False)
                set_topic_icon(t, "got")
                tasks_update(lambda d, sid=sid, k=t.get("topic_kind"): d.get(sid) is not None and d[sid].update(topic_kind=k))
        return
    r = send(chat, "会话：tg-dispatch\n📨 收到，处理中…", reply_to=msg, thread=thread)
    receipt_set(chat, msg, r["message_id"])


def cmd_receipt_move(chat, msg, to_mid, base):
    """语音：转写消息发出后，回执搬到转写消息上（消息 595）——删掉早先那条「📨 收到」，
    以后的去向（已转交/已处理/排队）都追加在转写消息末尾，用户看到的最后一条就有后续。"""
    for _ in range(6):   # 入队时的回执是异步发的，稍等
        if receipt_get(chat, msg):
            break
        time.sleep(0.5)
    old = receipt_get(chat, msg)
    if old and old.get("mid") and old.get("mid") != to_mid:
        try:
            api("deleteMessage", chat_id=chat, message_id=old["mid"])
        except Exception:
            pass
    receipt_set(chat, msg, to_mid, base=base)
    receipt_edit(chat, msg, "📨 收到，处理中…")


def _status_line(text):
    """完整回执文字 → 追加在转写消息末尾的一行（去掉 #claude、会话行）。"""
    lines = [l for l in text.splitlines() if l.strip() and not l.startswith("#claude") and not l.startswith("会话：")]
    return "→ " + " ".join(lines).lstrip("→ ").strip()


def receipt_edit(chat, msg, text, markup=None):
    """把这条消息的回执改成 text（转写回执是在原文后追加一行）；没有回执或改失败返回 False（调用方再新发）。"""
    rc = receipt_get(chat, msg)
    if not rc:
        return False
    if rc.get("base"):
        text = rc["base"] + "\n" + _status_line(text)
    return _receipt_write(chat, msg, rc, text)


def _receipt_write(chat, msg, rc, text):
    if not rc.get("mid"):   # lazy 回执：不发不改，只记文字；返回 -1（真值，调用方别再另发）
        with Lock("receipts"):
            d = load_json(RECEIPTS, {})
            k = f"{chat}:{msg}"
            if k in d:
                d[k]["text"] = text
                save_json(RECEIPTS, d)
        return -1
    try:
        api("editMessageText", chat_id=chat, message_id=rc["mid"], text=text[:4000], parse_mode="HTML",
            link_preview_options={"is_disabled": True})
    except Exception as e:
        if "not modified" not in str(e).lower():
            log(f"改回执失败 {scrub(e)!r}"[:200])
            return False
    with Lock("receipts"):
        d = load_json(RECEIPTS, {})
        k = f"{chat}:{msg}"
        if k in d:
            d[k]["text"] = text
            save_json(RECEIPTS, d)
    return rc["mid"]


def receipt_append(chat, msg, line, replace_prefix=None):
    """在回执当前内容后追加一行（replace_prefix：先去掉以它开头的旧行，如「⏳ 已唤起」）。"""
    rc = receipt_get(chat, msg)
    if not rc or not (rc.get("text") or rc.get("lazy")):
        return False
    lines = (rc.get("text") or "").split("\n")
    if replace_prefix:
        lines = [l for l in lines if not l.startswith(replace_prefix)]
    return _receipt_write(chat, msg, rc, "\n".join(lines + [line]))


# ---------- 首行：受理后把会话的第一句输出尽快显示在回执里（消息 610） ----------

FIRST_WAIT = 20     # 秒：这么久还没首行，先写「已唤起，等待首次输出」
FIRST_MAX = 600     # 秒：最多等这么久（消息 653：只要它的第一句话，命令行输出不算，等得久一点）


def first_output(path, since, offset, marker=None, state=None):
    """会话记录里 since（epoch 秒）之后第一条 assistant 输出：文字的第一行，或工具调用的说明。返回 (文字或 None, 新 offset)。
    marker：先要在非 assistant 行里看到它（这条消息送进会话的那一行，如「消息 610」），之后的输出才算；state 记是否已看到。"""
    state = state if state is not None else {}
    from datetime import datetime
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return None, offset
    end = data.rfind(b"\n") + 1   # 只处理完整的行
    for line in data[:end].decode("utf-8", "replace").splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if e.get("type") != "assistant":
            if marker and not state.get("seen") and re.search(re.escape(marker) + r"(?!\d)", line):
                state["seen"] = True
            continue
        if marker and not state.get("seen"):
            continue
        try:
            ts = datetime.fromisoformat(e.get("timestamp", "").replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        if ts < since:
            continue
        for b in (e.get("message") or {}).get("content") or []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and b.get("text", "").strip():
                # 消息 653：要的是它开口的第一句话（大体方向），取第一段，工具调用/命令输出不算
                para = re.split(r"\n\s*\n", b["text"].strip())[0]
                return re.sub(r"\s+", " ", re.sub(r"[*`#>]", "", para)).strip(), offset + end
            if b.get("type") == "tool_use":
                state["tool"] = True   # 已开始干活但还没说话：只给个提示
    return None, offset + end


def cmd_firstline(chat, msg, sid, since):
    """受理后台监视：增量读会话记录尾部，第一条输出一出现就追加到回执「首行：…」。"""
    t0 = time.time()
    p = None
    offset = 0
    waited_note = False
    marker = f"消息 {msg}"
    state = {}
    while time.time() - t0 < FIRST_MAX:
        if time.time() - t0 > 60 and marker and not state.get("seen"):   # 一分钟没看到这条消息本身：退回按时间取
            marker, offset = None, max(0, (os.path.getsize(p) if p else 0) - 300_000)
        for k, v in load_json(TASKS, {}).items():   # resume 分叉后改挂了新 id：跟着看新的记录
            if sid in (v.get("prev_sids") or []):
                sid, p = k, None
        if p is None:
            p = transcript(sid)
            if p:
                offset = max(0, os.path.getsize(p) - 300_000)
        if p:
            line, offset = first_output(p, since, offset, marker, state)
            if line:
                rc = receipt_get(chat, msg)
                if rc and rc.get("lazy") and not rc.get("mid"):
                    firstline_msg(chat, msg, sid, rc, line)
                else:
                    receipt_append(chat, msg, "💬 首行：" + esc(mask(line))[:200], replace_prefix="⏳")
                log(f"首行 msg {msg} 用时 {time.time() - since:.0f}s")
                return
        if state.get("tool") and waited_note != "tool":
            receipt_append(chat, msg, "⏳ 已开始处理，等它的第一句话…", replace_prefix="⏳")
            waited_note = "tool"
        elif not waited_note and time.time() - t0 > FIRST_WAIT:
            receipt_append(chat, msg, "⏳ 已唤起，等待首次输出…")
            waited_note = True
        time.sleep(2)
    receipt_append(chat, msg, f"⏳ {FIRST_MAX // 60} 分钟内它还没说话（可能一直在跑命令），可以点看板的「催进度」", replace_prefix="⏳")


def firstline_msg(chat, msg, sid, rc, line):
    """lazy 回执：会话第一句输出单独发一条（静音、不回复用户消息），发到任务话题；用户消息不在该话题时附原消息链接。"""
    t = load_json(TASKS, {}).get(sid) or {}
    for v in load_json(TASKS, {}).values():
        if not t and sid in (v.get("prev_sids") or []):
            t = v
    thread = t.get("thread") or rc.get("thread")
    name = t.get("alias") or t.get("name") or "?"
    text = f"会话：{esc(name)}\n💬 {esc(mask(line))[:300]}"
    if (rc.get("thread") or None) != (thread or None):
        text += f"\n<a href=\"{msg_link(chat, msg, rc.get('thread'))}\">原消息</a>"
    try:
        r = send(chat, text, thread=thread)
        with Lock("receipts"):
            d = load_json(RECEIPTS, {})
            k = f"{chat}:{msg}"
            if k in d:
                d[k].update(mid=r["message_id"], lazy=False, text=text)
                save_json(RECEIPTS, d)
    except Exception as e:
        log(f"发首行消息失败 {scrub(e)!r}"[:200])


def spawn_firstline(chat, msg, sid, since):
    if DRY:
        return
    try:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "firstline", "--chat", str(chat), "--msg", str(msg),
                          "--sid", sid, "--since", str(since)], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        log(f"启动首行监视失败 {e!r}"[:200])


def receipt_drop(chat, msg):
    rc = receipt_get(chat, msg)
    if not rc:
        return
    if not rc.get("mid"):
        pass
    elif rc.get("base"):   # 转写消息不能删：末尾写「已处理」
        receipt_edit(chat, msg, "→ 已处理（调度会话直接回复了）")
    else:
        try:
            api("deleteMessage", chat_id=chat, message_id=rc["mid"])
        except Exception:
            pass
    receipt_set(chat, msg, None)


# ---------- after：接单回执 ----------

ACK_ACTIONS = {"new", "resume", "send", "send+resume", "answered+send", "broadcast", "coordinate"}


def bypass_recs(want, t0, recs, ags):
    """调度会话绕过 tg-run.py/routes 直接 claude --bg 开的会话：这轮期间新出现、routes 没记、任务表里也没有的后台会话。
    本轮只有一条消息时才认作它的新任务（多条无法判断归属，只记日志）。"""
    if not t0:
        return []
    known = {(resolve(ags, r) or {}).get("sessionId") for r in recs}
    tasks = load_json(TASKS, {})
    fresh = [a for a in ags if (a.get("startedAt") or 0) / 1000 >= t0 and a.get("kind") in (None, "background")
             and a.get("sessionId") not in known and a.get("sessionId") not in tasks and a.get("name") != "tg-dispatch"
             and fork_parent(a["sessionId"]) not in tasks]
    if not fresh:
        return []
    if len(want) != 1:
        log(f"本轮有 {len(fresh)} 个没记账的新会话，消息不止一条，无法判断归属：{[a.get('name') for a in fresh]}")
        return []
    (c, m), = want
    log(f"兜底：没记账的新会话 {[a.get('name') for a in fresh]} 认作消息 {m} 的任务")
    return [{"msg_id": m, "chat": c, "action": "new", "target": a.get("name"), "session_id": a["sessionId"],
             "summary": a.get("name"), "bypass": True} for a in fresh]


def cmd_after(msgs, offset, t0=None):
    want, threads = set(), {}
    for x in msgs.split(","):
        if x:
            c, m, *th = x.split(":")
            want.add((int(c), int(m)))
            if th and th[0]:
                threads[(int(c), int(m))] = int(th[0])
    new_recs = [r for r in routes_since(offset) if (r.get("chat"), r.get("msg_id")) in want]
    recs = [dict(r, thread=r.get("thread") or threads.get((r.get("chat"), r.get("msg_id"))))
            for r in new_recs if r.get("action") in ACK_ACTIONS and not r.get("ack")]
    acked = {(r["chat"], r["msg_id"]) for r in recs}
    direct = {(r.get("chat"), r.get("msg_id")) for r in new_recs if r.get("action") == "topic"}
    ags = agents()
    try:
        recs += bypass_recs(want, t0, recs, ags)
    except Exception as e:
        log(f"兜底检查出错 {e!r}"[:200])
    acked |= {(r["chat"], r["msg_id"]) for r in recs}
    for c, m in want - acked - direct:   # 调度会话直接答了/忽略了：回执没用了，删掉
        receipt_drop(c, m)
    if not recs:
        return
    for _ in range(5):   # 新会话刚起，agents 里可能还没有
        if all(resolve(ags, r) for r in recs if r.get("action") == "new"):
            break
        time.sleep(3)
        ags = agents()
    by_msg = {}
    for r in recs:
        by_msg.setdefault((r["chat"], r["msg_id"]), []).append(r)
    for (chat, mid), rs in by_msg.items():
        try:
            ack_one(chat, mid, rs, ags)
        except Exception as e:
            log(f"回执 msg {mid} 失败 {scrub(e)!r}"[:300])


def ack_one(chat, mid, rs, ags):
    lines, thread_note = [], None
    first_name = None
    first_sid = None
    for r in rs:
        a = resolve(ags, r)
        name = (a or {}).get("name") or str(r.get("target"))[:60]
        first_name = first_name or name
        summ = mask(r.get("summary") or "")
        if a:
            sid = a["sessionId"]
            first_sid = first_sid or sid
            is_new = r.get("action") == "new"

            def upd(t, a=a, r=r, sid=sid, is_new=is_new):
                cur = t.get(sid)
                if cur is None and not is_new:   # 转给不在表里的老会话：也记上，方便看板和话题路由
                    cur = {"sid": sid, "chat": chat, "msg_id": mid, "summary": summ, "created": time.time(),
                           "legacy": True}
                elif cur is None:
                    cur = {"sid": sid, "chat": chat, "msg_id": mid, "summary": summ, "created": time.time()}
                if cur.get("alias") is None and a.get("name") and not re.fullmatch(r"tg-\d+", a["name"]):
                    cur["alias"] = a["name"]   # 最初的会话名当稳定展示名，之后 resume 改名也不变
                cur.update(name=a.get("name"), short=a.get("id"), cwd=a.get("cwd"))
                cur.setdefault("msgs", [])
                if mid not in cur["msgs"]:
                    cur["msgs"].append(mid)
                cur["msgs"] = cur["msgs"][-50:]
                cur["last_msg"] = mid
                t[sid] = cur
                return dict(cur)
            cur = tasks_update(upd)
            # 兜底（消息 636）：调度会话转给的任何会话（新开、转达、续接）还没话题的，都补建话题并登记
            if TOPICS and not cur.get("thread") and not cur.get("archived") and a.get("name") != "tg-dispatch":
                origin_thread = r.get("thread")   # 用户自己在某个话题里发的新任务：就用那个话题
                try:
                    th = origin_thread or create_topic(chat, name, sid, summ)
                    tasks_update(lambda t, sid=sid, th=th: t[sid].update(thread=th, topic_kind="run"))
                    cur["thread"] = th
                    if not origin_thread and not QUIET_RECEIPT:   # 消息 1624：不发「已接单」，首行消息里带原消息链接
                        send(chat, f"会话：{esc(name)}\n<b>已接单</b>：{esc(summ)}\n"
                               f"原消息：<a href=\"{msg_link(chat, mid)}\">{mid}</a>\n"
                               "这个任务的汇报和追问都在本话题里，直接在话题里说话就会送到这个会话。",
                         thread=th)   # 静音（消息 1583）：接单是确认性消息，结论才响铃
                    thread_note = th
                except Exception as e:
                    log(f"建话题失败 {name} {scrub(e)!r}"[:300])
            verb = "已接单" if is_new else "已转给"
            where = (f" · <a href=\"{topic_link(chat, cur['thread'])}\">话题</a>"
                     if cur.get("thread") else "")
            lines.append(f"{verb} <code>{esc(name)}</code>（{esc(a.get('id'))}）{where}：{esc(summ)}")
        else:
            lines.append(f"已转给 {esc(name)}：{esc(summ)}（没在会话列表里找到它，看板里不显示）")
    head = f"会话：{esc(first_name)}\n" if len(rs) == 1 else "会话：tg-dispatch\n"
    rc = receipt_get(chat, mid)
    if QUIET_RECEIPT and not rc:   # 没有回执记录（过期等）：也不另发确认，只起首行监视
        receipt_set(chat, mid, None, lazy_thread=rs[0].get("thread") or 0)
        rc = receipt_get(chat, mid)
    if receipt_edit(chat, mid, head + "\n".join(lines)):
        if first_sid:   # 首行：从入队时刻起看它的第一句输出
            spawn_firstline(chat, mid, first_sid, (rc or {}).get("t", time.time() - 60) - 2)
    else:
        send(chat, head + "\n".join(lines), reply_to=mid, thread=rs[0].get("thread"))
    log(f"回执 msg {mid}：{len(rs)} 条" + (f"，话题 {thread_note}" if thread_note else ""))


# ---------- 看板 ----------

def task_rows(ags, now=None):
    now = now or time.time()
    tasks = load_json(TASKS, {})
    by_name = {}
    for r in all_routes():
        if r.get("target") and r.get("action") not in ("footer", "topic"):
            by_name[str(r["target"])] = r
    rows = []
    for a in ags:
        if a.get("kind") not in (None, "background"):
            continue
        sid = a.get("sessionId")
        t = tasks.get(sid) or {}
        kind = classify(a)
        if t.get("stopped") and not a.get("pid"):
            kind = "stopped"
        act = last_activity(a)
        if kind in ("done", "stopped", "failed", "?") and now - act > DONE_SHOW_H * 3600:
            continue
        summ = t.get("summary")
        if not summ:
            r = by_name.get(a.get("name") or "") or next(
                (r for k, r in by_name.items() if a.get("id") and a["id"] in k), None)
            summ = (r or {}).get("summary") or ""
        rows.append({"a": a, "t": t, "kind": kind, "act": act, "summary": mask(summ)})
    order = {"wait": 0, "failed": 1, "run": 2, "idle": 3, "?": 4, "done": 5, "stopped": 6}
    rows.sort(key=lambda x: (order[x["kind"]], -x["act"]))
    return rows


def board_text(rows, done=False):
    """默认：只列进行中/待命/等你/出错；done=True：只列 24 小时内完成/停止的。"""
    hidden = [x for x in rows if x["kind"] in HIDE_KINDS]
    rows = hidden if done else [x for x in rows if x["kind"] not in HIDE_KINDS]
    cnt = {}
    for x in rows:
        cnt[x["kind"]] = cnt.get(x["kind"], 0) + 1
    title = "<b>✅ 24 小时内完成/停止的任务</b>" if done else "<b>📋 任务看板</b>"
    summary = " · ".join(f"{ICON[k]} {LABEL[k]} {cnt[k]}" for k in ICON if cnt.get(k)) or (
        "没有" if done else "没有进行中的任务")
    if not done and hidden:
        summary += f"\n（另有 {len(hidden)} 个已完成/停止，不在这里列；发 <code>/tasks done</code> 查看）"
    out = [title, summary]
    shown = {}
    for x in rows:
        k = x["kind"]
        shown[k] = shown.get(k, 0) + 1
        if shown[k] > (25 if done else 15):
            continue
        if shown[k] == 1:
            out.append(f"\n<b>{ICON[k]} {LABEL[k]}</b>")
        a, t = x["a"], x["t"]
        title = esc(task_title(x))
        if t.get("thread"):
            title = f"<a href=\"{topic_link(t['chat'], t['thread'])}\">{title}</a>"
        elif t.get("msg_id"):
            title = f"<a href=\"{msg_link(t['chat'], t['msg_id'])}\">{title}</a>"
        extra = f" · 等了 {dur(time.time() - x['act'])}" if k == "wait" else f" · {hm(x['act'])}"
        out.append(f"• {title}" + extra)
    return "\n".join(out)


def fork_parent(sid):
    """会话记录开头的 derived-from 记录 → 它分叉自哪个 session（claude --resume 会分叉）。没有返回 ""。"""
    p = transcript(sid)
    if not p:
        return ""
    try:
        with open(p) as f:
            for k, line in enumerate(f):
                if k > 40:
                    break
                if '"derived-from"' not in line:
                    continue
                e = json.loads(line)
                forks = [x.get("id") for x in e.get("sessions") or [] if x.get("via") == "fork" and x.get("id")]
                return forks[-1] if forks else ""
    except Exception:
        pass
    return ""


def follow_forks(ags, st):
    """任务表里的 session 被 resume（不论谁做的）分叉出新 session 后，把任务改挂到最新的那个。"""
    cache = st.setdefault("forks", {})
    children = {}
    for a in ags:
        sid = a.get("sessionId")
        if not sid:
            continue
        if sid not in cache:
            cache[sid] = fork_parent(sid)
        if cache[sid]:
            children.setdefault(cache[sid], []).append(a)
    live = {a.get("sessionId") for a in ags}
    for k in list(cache):   # 只留现存会话的缓存
        if k not in live:
            cache.pop(k)
    moves = {}
    for sid in load_json(TASKS, {}):
        cur = sid
        for _ in range(20):
            kids = children.get(cur)
            if not kids:
                break
            cur = max(kids, key=lambda a: a.get("startedAt") or 0)["sessionId"]
        if cur != sid:
            moves[sid] = next(a for a in ags if a.get("sessionId") == cur)
    if moves:
        def upd(t):
            for old, n in moves.items():
                if old not in t:
                    continue
                v = t.pop(old)
                ex = t.get(n["sessionId"])
                if ex:   # 新会话已单独登记过（比如调度会话转消息时）：合并，话题和原消息以老任务为准
                    old_msgs, old_prev = v.get("msgs") or [], v.get("prev_sids") or []
                    keep = {k: v.get(k) for k in ("thread", "msg_id", "summary", "created", "topic_base", "topic_kind", "alias")
                            if v.get(k) is not None}
                    v.update({k: x for k, x in ex.items() if x not in (None, "", [])})
                    v.update(keep)
                    v["msgs"] = sorted(set(old_msgs + (ex.get("msgs") or [])))[-50:]
                    v["prev_sids"] = old_prev + (ex.get("prev_sids") or [])
                    v.pop("legacy", None) if not ex.get("legacy") or not v.get("legacy") else None
                v["prev_sids"] = (v.get("prev_sids") or []) + [old]
                v.update(sid=n["sessionId"], short=n.get("id"), name=n.get("name") or v.get("name"))
                t[n["sessionId"]] = v
        tasks_update(upd)
        for old, n in moves.items():
            log(f"任务跟随分叉 {old[:8]} → {n['sessionId'][:8]}（{n.get('name')}）")


def cmd_refresh():
    with Lock("board", block=False) as got:
        if not got:
            return
        ags = agents()
        st = load_json(BOARD, {})
        try:
            follow_forks(ags, st)
        except Exception as e:
            log(f"跟踪分叉出错 {scrub(e)!r}"[:200])
        save_json(BOARD, st)
        if footer:   # 页脚：连发后安静了再合并移到底部（消息 765/777）
            try:
                n = footer.flush(fcall)
                if n:
                    log(f"页脚合并处理 {n} 个")
            except Exception as e:
                log(f"页脚 flush 出错 {scrub(e)!r}"[:200])
        rows = task_rows(ags)
        body = board_text(rows)
        now = time.time()
        if body != st.get("body") or now - st.get("edited", 0) > 1800:
            text = body + f"\n\n<i>更新 {hm(now)} · 发 /tasks 看详情和按钮 · 新任务请在 General 发</i>"
            mid = st.get("message_id")
            if BOARD_TOPIC and not st.get("thread"):   # 迁到专用话题：建话题，旧的 General 看板删掉
                st["thread"] = api("createForumTopic", chat_id=BOARD_CHAT, name=BOARD_TOPIC)["message_thread_id"]
                log(f"建看板话题 {st['thread']}")
                if mid:
                    try:
                        api("deleteMessage", chat_id=BOARD_CHAT, message_id=mid)
                    except Exception as e:
                        log(f"删旧看板失败 {scrub(e)!r}"[:200])
                mid = None
                save_json(BOARD, st)
            ok = False
            if mid:
                try:
                    api("editMessageText", chat_id=BOARD_CHAT, message_id=mid, text=text, parse_mode="HTML",
                        link_preview_options={"is_disabled": True})
                    ok = True
                except Exception as e:
                    if "not modified" in str(e).lower():
                        ok = True
                    else:
                        log(f"编辑看板失败，改发新的 {scrub(e)!r}"[:300])
            if not ok:
                old_mid = mid
                m = send(BOARD_CHAT, text, thread=st.get("thread"))
                mid = m["message_id"]
                if old_mid:   # 看板话题里只留一条
                    try:
                        api("deleteMessage", chat_id=BOARD_CHAT, message_id=old_mid)
                    except Exception:
                        pass
                try:
                    api("pinChatMessage", chat_id=BOARD_CHAT, message_id=mid, disable_notification=True)
                except Exception as e:
                    log(f"置顶看板失败 {scrub(e)!r}"[:300])
                log(f"新看板消息 {mid}")
            st.update(message_id=mid, body=body, edited=now)
            save_json(BOARD, st)
        housekeeping(rows, st)
        try:
            clean_board_topic(st)
        except Exception as e:
            log(f"看板话题清理出错 {scrub(e)!r}"[:200])


# ---------- 阶段 3：话题状态、blocked 提醒、自动 stop、每日清单 ----------

def housekeeping(rows, st):
    now = time.time()
    changed = {}
    for x in rows:
        a, t, kind = x["a"], x["t"], x["kind"]
        sid = a.get("sessionId")
        if not t:   # 只管 TG 任务（tasks.json 里有的）
            continue
        upd = {}
        if t.get("thread") and TOPICS:
            if t.get("topic_kind") != kind:
                tt = dict(t)
                set_topic_icon(tt, kind)
                upd["topic_kind"] = tt.get("topic_kind")
        # live 梗概由 `board.py live` 循环每 10 秒做（消息 509），这里不管
        # blocked 提醒：每段 blocked 只提醒一次
        if kind == "wait":
            since = t.get("blocked_since") or now
            upd["blocked_since"] = since
            if BLOCKED_REMIND_MIN and not t.get("reminded") and now - x["act"] > BLOCKED_REMIND_MIN * 60:
                try:
                    send(t["chat"], f"会话：{esc(a.get('name'))}\n⏰ 这个会话在等你，已经 "
                                    f"{dur(now - x['act'])}没动静了。往上翻它的提问，或在这里直接回复。",
                         reply_to=None if t.get("thread") else t.get("last_msg") or t.get("msg_id"),
                         thread=t.get("thread"), silent=False)
                    upd["reminded"] = True
                    log(f"blocked 提醒 {a.get('name')}")
                except Exception as e:
                    log(f"blocked 提醒失败 {scrub(e)!r}"[:300])
        elif t.get("blocked_since"):
            upd.update(blocked_since=None, reminded=False)
        # 自动 stop：done 且进程还在、空闲超过 AUTOSTOP_MIN 分钟。只停不删
        if (AUTOSTOP_MIN and kind == "done" and a.get("pid") and a.get("status") != "busy"
                and now - x["act"] > AUTOSTOP_MIN * 60 and not t.get("no_autostop") and (t.get("stopped") or 0) < x["act"]
                and reported_conclusion(sid)):
            r = sh([CLAUDE, "stop", a["id"]], timeout=40) if not DRY else subprocess.CompletedProcess([], 0, "", "")
            log(f"自动 stop {a.get('name')} ({a['id']}) rc={r.returncode} {(r.stdout + r.stderr).strip()[-150:]!r}")
            if r.returncode == 0:
                upd.update(stopped=now, stopped_by="auto")
                if t.get("thread") and not t.get("closed"):
                    try:
                        api("editForumTopic", chat_id=t["chat"], message_thread_id=t["thread"],
                            icon_custom_emoji_id=icon_id("done"))
                        send(t["chat"], f"会话：{esc(a.get('name'))}\n已完成，空闲 {AUTOSTOP_MIN} 分钟后自动停止"
                                        "（对话和 worktree 都保留）。话题已关闭；在这里再说话会重新打开并唤起它。",
                             thread=t["thread"])
                        api("closeForumTopic", chat_id=t["chat"], message_thread_id=t["thread"])
                        upd.update(closed=True, topic_kind="done")
                    except Exception as e:
                        log(f"关闭话题失败 {scrub(e)!r}"[:300])
        if upd:
            changed[sid] = upd
    if changed:
        tasks_update(lambda t: [t[s].update(u) for s, u in changed.items() if s in t])
    daily(st)


def status_text(a, kind):
    """底部消息末尾的状态（消息 512）：在跑 → ⏳ 进行中 + 最新输出；等你 → ❓；其他 → None（清掉）。"""
    if kind == "run":
        last = mask(last_text(a["sessionId"], 600)).strip()
        last = esc(last[-400:]) if last else "（还没有输出）"
        return (f"⏳ <b>进行中</b> · {time.strftime('%H:%M:%S', time.localtime(last_activity(a)))}"
                f"\n<blockquote expandable>{last}</blockquote>")
    if kind == "wait":
        w = a.get("waitingFor")
        return f"❓ <b>在等你</b>" + (f"（{esc(w)}）" if w else "") + f" · 从 {hm(last_activity(a))} 起"
    return None


def live_text(a, act):
    last = mask(last_text(a["sessionId"], 600)).strip()
    last = last[-500:] if last else "（还没有输出）"
    return (f"会话：{esc(a.get('name'))}\n⏳ <b>进行中</b> · 最近活动 {time.strftime('%H:%M:%S', time.localtime(act))}"
            f"（每 {LIVE_EVERY} 秒更新，做完会删掉这条）\n"
            f"<blockquote expandable>{esc(last)}</blockquote>")


def live_update(a, t, kind):
    """返回要写回任务的字段（没有变化返回 None）。"""
    mid = t.get("live_mid")
    if kind == "run":
        text = live_text(a, last_activity(a))
        if mid and text == t.get("live_text"):
            return None
        if mid:
            try:
                api("editMessageText", chat_id=t["chat"], message_id=mid, text=text, parse_mode="HTML",
                    link_preview_options={"is_disabled": True})
                return {"live_text": text}
            except Exception as e:
                if "not modified" in str(e).lower():
                    return {"live_text": text}
                log(f"更新 live 消息失败，改发新的 {scrub(e)!r}"[:200])
        r = send(t["chat"], text, thread=t["thread"])
        return {"live_mid": r["message_id"], "live_text": text}
    if mid:   # 不在跑了：删掉进行中消息（结论由会话自己发）
        try:
            api("deleteMessage", chat_id=t["chat"], message_id=mid)
        except Exception:
            pass
        return {"live_mid": None, "live_text": None}
    return None


LIVE_EVERY = 10   # 秒（消息 509：首条回执要快，之后 10 秒刷新一次进行中消息）


def cmd_live():
    """常驻小循环：每 LIVE_EVERY 秒刷新任务话题里的「⏳ 进行中」消息（内容变了才编辑；429 按 retry_after 退避）。
    单实例（.live.lock）；board.py 文件改了或跑满 1 小时就退出，由 poll.py 守护进程重新拉起。"""
    with Lock("live", block=False) as got:
        if not got:
            return
        me = Path(__file__).stat().st_mtime
        end = time.time() + 3600
        while time.time() < end and Path(__file__).stat().st_mtime == me:
            t0 = time.time()
            pause = LIVE_EVERY
            try:
                tasks = load_json(TASKS, {})
                todo = {s: t for s, t in tasks.items() if t.get("thread") and (t.get("live_mid") or not t.get("archived"))}
                if todo:
                    ags = {a.get("sessionId"): a for a in agents()}
                    changed = {}
                    for sid, t in todo.items():
                        a = ags.get(sid)
                        if not a:
                            continue
                        if t.get("live_mid"):   # 旧做法的单独「进行中」消息：删掉，状态改放在底部消息末尾
                            try:
                                api("deleteMessage", chat_id=t["chat"], message_id=t["live_mid"])
                            except Exception:
                                pass
                            changed[sid] = {"live_mid": None, "live_text": None}
                        if footer:
                            footer.set_status(t["chat"], t["thread"], fcall, status_text(a, classify(a)), a.get("name"))
                    if changed:
                        tasks_update(lambda tt: [tt[s].update(u) for s, u in changed.items() if s in tt])
            except Exception as e:
                m = re.search(r"retry after (\d+)", str(e))
                if m:
                    pause = max(pause, int(m.group(1)) + 1)
                    log(f"live 被限流，暂停 {pause} 秒")
                else:
                    log(f"live 出错 {scrub(e)!r}"[:200])
            time.sleep(max(1, pause - (time.time() - t0)))


def daily(st, ags=None):
    if DAILY_HOUR < 0:
        return
    now = time.localtime()
    today = time.strftime("%Y-%m-%d", now)
    if now.tm_hour < DAILY_HOUR or st.get("daily") == today:
        return
    if ags is None:
        ags = _last_agents or agents()
    old = []
    for a in ags:
        if a.get("pid") or a.get("kind") not in (None, "background"):
            continue
        act = last_activity(a)
        if time.time() - act > 24 * 3600:
            old.append((act, a))
    if not old:
        st["daily"] = today
        save_json(BOARD, st)
        return
    old.sort(key=lambda x: x[0])
    lines = [f"• <code>{esc(a.get('id'))}</code> {esc(a.get('name'))} · 最后活动 "
             f"{time.strftime('%m-%d %H:%M', time.localtime(act))} · <code>{esc(a.get('cwd'))}</code>"
             for act, a in old[:20]]
    send(BOARD_CHAT, "会话：tg-dispatch\n<b>🧹 每日清理清单</b>\n以下后台会话已停、超过 24 小时没动静，"
                     "可以考虑 <code>claude rm</code>（会删它的 worktree，对话保留）。<b>我不会自动删</b>；要删哪些回复这条告诉我。\n"
         + "\n".join(lines) + (f"\n…另有 {len(old) - 20} 个更新的" if len(old) > 20 else ""))
    st["daily"] = today
    save_json(BOARD, st)
    log(f"每日清单 {len(old)} 个")


# ---------- /tasks 与按钮 ----------

def cmd_topicname(chat, thread, name):
    """话题被改名（多半是用户手改）：记下名字主体，之后改状态图标时保留用户起的名字。"""
    base = ICON_TAIL.sub("", name).strip()

    def upd(t):
        for v in t.values():
            if v.get("chat") == chat and v.get("thread") == thread:
                v["topic_base"] = base
    tasks_update(upd)


def clean_board_topic(st):
    if not footer:
        return
    pend = {(i.get("chat"), i.get("msg_id")) for i in load_json(HERE / "pending.json", [])}
    n, perm = footer.run_cleanup(fcall, pend, keep_ids={st.get("message_id")})
    if perm and not st.get("clean_perm_warned"):
        st["clean_perm_warned"] = time.time()
        save_json(BOARD, st)
        send(BOARD_CHAT, "会话：tg-dispatch\n清理任务目录话题失败：bot 没有删除消息的权限。"
                         "请在群设置 → 管理员 → 选中 bot → 打开「删除消息」。")


def cmd_tasks(chat, mid, thread, done=False):
    ags = agents()
    rows = [x for x in task_rows(ags) if (x["kind"] in HIDE_KINDS) == done]
    kb, row = [], []
    for x in rows:
        a = x["a"]
        row.append({"text": f"{ICON[x['kind']]} {task_title(x, 20)}",
                    "callback_data": f"t:{a['id']}:i"})
        if len(row) == 2:
            kb.append(row); row = []
        if len(kb) >= 15:
            break
    if row:
        kb.append(row)
    kb.append([{"text": "📋 看进行中的" if done else "✅ 查看已完成", "callback_data": "t:list:" + ("live" if done else "done")}])
    send(chat, board_text(task_rows(ags), done) + "\n\n<i>点下面的按钮看详情、催进度、停止、重新唤起</i>",
         reply_to=mid, thread=thread, markup={"inline_keyboard": kb})


def answer_cb(cq, text):
    try:
        api("answerCallbackQuery", callback_query_id=cq["id"], text=text[:190])
    except Exception as e:
        log(f"answerCallbackQuery 失败 {scrub(e)!r}"[:200])


def cmd_cb(cq):
    m = cq.get("message") or {}
    chat, cmid = m.get("chat", {}).get("id"), m.get("message_id")
    thread = m.get("message_thread_id") if m.get("is_topic_message") else None
    if cq.get("from", {}).get("id") not in ALLOWED_USERS or chat not in CHATS:
        return answer_cb(cq, "只认群主本人")
    lm = re.fullmatch(r"t:list:(done|live)", cq.get("data") or "")
    if lm:
        answer_cb(cq, "见下方")
        return cmd_tasks(chat, cmid, thread, lm.group(1) == "done")
    mm = re.fullmatch(r"t:([0-9a-f]{6,12}):([inrsSx])", cq.get("data") or "")
    if not mm:
        return answer_cb(cq, "未知按钮")
    short, act = mm.groups()
    ags = agents()
    a = find_agent(ags, short)
    if not a:
        return answer_cb(cq, "找不到这个会话（可能已被删除）")
    name, sid = a.get("name") or a["id"], a["sessionId"]
    t = load_json(TASKS, {}).get(sid) or {}
    log(f"看板按钮 {act} {name}")
    if act == "i":
        answer_cb(cq, "详情见下方")
        kind = classify(a)
        link = ""
        if t.get("thread"):
            link = f"\n话题：<a href=\"{topic_link(t['chat'], t['thread'])}\">打开</a>"
        elif t.get("msg_id"):
            link = f"\n原消息：<a href=\"{msg_link(t['chat'], t['msg_id'])}\">{t['msg_id']}</a>"
        last = esc(mask(last_text(sid)))
        shown = t.get("alias") or name
        text = (f"会话：{esc(name)}\n{ICON[kind]} <b>{esc(shown)}</b>（<code>{esc(a['id'])}</code>"
                + (f"，现名 {esc(name)}" if shown != name else "") + "）\n"
                f"状态：{LABEL[kind]}（{esc(a.get('state'))}/{esc(a.get('status'))}）· 开始 "
                f"{hm((a.get('startedAt') or 0) / 1000)} · 最近活动 {hm(last_activity(a))}\n"
                f"目录：<code>{esc(a.get('cwd'))}</code>"
                + (f"\n任务：{esc(mask(t.get('summary', '')))}" if t.get("summary") else "") + link
                + (f"\n最后输出：\n<blockquote expandable>{last}</blockquote>" if last else ""))
        kb = [[{"text": "⏩ 催进度", "callback_data": f"t:{a['id']}:n"},
               {"text": "⏹ 停止", "callback_data": f"t:{a['id']}:s"},
               {"text": "🔄 重新唤起", "callback_data": f"t:{a['id']}:r"}]]
        send(chat, text, reply_to=cmid, thread=thread, markup={"inline_keyboard": kb})
    elif act == "s":
        answer_cb(cq, "再点一次确认")
        api("editMessageReplyMarkup", chat_id=chat, message_id=cmid, reply_markup={"inline_keyboard": [[
            {"text": f"⏹ 确认停止 {name[:20]}", "callback_data": f"t:{a['id']}:S"},
            {"text": "取消", "callback_data": f"t:{a['id']}:x"}]]})
    elif act == "x":
        answer_cb(cq, "已取消")
        api("editMessageReplyMarkup", chat_id=chat, message_id=cmid, reply_markup={"inline_keyboard": []})
    elif act == "S":
        if not a.get("pid"):
            answer_cb(cq, "它本来就没在运行")
        else:
            r = sh([CLAUDE, "stop", a["id"]], timeout=40) if not DRY else subprocess.CompletedProcess([], 0, "", "")
            ok = r.returncode == 0
            answer_cb(cq, "已停止（对话保留）" if ok else "停止失败")
            if ok:
                tasks_update(lambda tt: tt[sid].update(stopped=time.time(), stopped_by="user") if sid in tt else None)
            send(chat, f"会话：{esc(name)}\n" + ("⏹ 已停止（对话、worktree 都保留，可点「重新唤起」）" if ok
                 else f"停止失败：<code>{esc((r.stdout + r.stderr)[-300:])}</code>"), reply_to=cmid, thread=thread)
        api("editMessageReplyMarkup", chat_id=chat, message_id=cmid, reply_markup={"inline_keyboard": []})
    elif act in ("n", "r"):
        answer_cb(cq, "已发出")
        what = ("用户在 Telegram 看板上点了「催进度」：请简要汇报当前进度、卡在哪、预计还要多久；汇报完继续原来的工作。"
                if act == "n" else
                "用户在 Telegram 看板上点了「重新唤起」：请检查你还没做完的部分，继续做完并汇报；已经全部完成就简要汇报结论。")
        th = t.get("thread") or thread
        ok, info = deliver(a, what, chat, cmid, th)
        send(chat, f"会话：{esc(name)}\n" + (f"已送达（{esc(info)}）" if ok else f"没送到：{esc(info)}"),
             reply_to=cmid, thread=thread)


# ---------- 送达会话 ----------

def reply_howto(chat, msg, thread, name):
    env = f"TG_CHAT_ID={chat}" + (f" TG_THREAD_ID={thread}" if thread else "")
    return ("\n\n收到后先用一句话（不调用工具）说明你打算怎么做，这句会显示在 TG 回执里。"
            f"完成后或需要用户回答时，用中文发回：{env} ~/.claude/skills/tg-send/send.py --reply-to {msg} \"<内容>\""
            f"，正文第一行写「会话：{name}」。只有带 **结论** 小标题的消息会响铃，中途进度自动静音；要用户回答的问题也写在 **结论** 下。"
            + (f"这个任务在 Telegram 话题 {thread} 里，**以后发 TG 都带 TG_THREAD_ID={thread}**，发到话题里。" if thread else "")
            + "格式：代码、路径、文件名、命令用反引号；标题用 **粗体**；结构：第一行「会话：名」→ 详细内容 → 单独一行 --- → "
              "**任务** 小标题下一句话 → **结论** 小标题下写结论；回复简洁。遇到会卡住的情况命令都设超时"
              "（macOS 没有 timeout 命令，用 perl -e 'alarm N; exec @ARGV' …）。")


def rekey(old_sid, new_short):
    """resume 分叉出新 session 后，任务表改挂到新 session id（旧的记进 prev_sids）。"""
    try:
        n = find_agent(agents(), new_short)
    except Exception as e:
        log(f"rekey 查会话失败 {e!r}"[:200])
        return
    if not n or n["sessionId"] == old_sid:
        return

    def upd(t):
        if old_sid in t:
            cur = t.pop(old_sid)
            cur["prev_sids"] = (cur.get("prev_sids") or []) + [old_sid]
            cur.update(sid=n["sessionId"], short=n.get("id"), name=n.get("name") or cur.get("name"))
            t[n["sessionId"]] = cur
    tasks_update(upd)
    log(f"任务改挂 {old_sid[:8]} → {n['sessionId'][:8]}")


# ---------- 上下文闸门：旧会话太长就换新会话接力（消息 621） ----------

CTX_LIMIT = 150_000             # token：最近一次请求的 input+cache_read+cache_creation 超过它算「很长」
CTX_FILE_LIMIT = 2 * 2 ** 20    # 读不到用量时按记录文件大小粗估
CACHE_WARM = 55 * 60            # 秒：最后一次请求在这之内，提示缓存（1 小时）还热，再长也不交接（消息 673）


def last_request_age(sid):
    """距会话最后一次模型请求（记录里最后一条带 usage 的 assistant）的秒数；读不到返回 None。"""
    from datetime import datetime
    p = transcript(sid)
    if not p:
        return None
    with open(p, "rb") as f:
        f.seek(max(0, os.path.getsize(p) - 400_000))
        lines = f.read().decode("utf-8", "replace").splitlines()
    for line in reversed(lines):
        if '"usage"' not in line:
            continue
        try:
            ts = json.loads(line).get("timestamp", "")
            return time.time() - datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except (json.JSONDecodeError, ValueError, AttributeError):
            continue
    return None


def ctx_size(sid):
    """(token 数或 None, 记录文件字节数)。token 取记录末尾最近一条 assistant 的 usage。"""
    p = transcript(sid)
    if not p:
        return None, 0
    size = os.path.getsize(p)
    with open(p, "rb") as f:
        f.seek(max(0, size - 400_000))
        lines = f.read().decode("utf-8", "replace").splitlines()
    for line in reversed(lines):
        if '"usage"' not in line:
            continue
        try:
            u = (json.loads(line).get("message") or {}).get("usage") or {}
        except json.JSONDecodeError:
            continue
        n = sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        if n:
            return n, size
    return None, size


def too_long(sid):
    n, size = ctx_size(sid)
    long_ = (n > CTX_LIMIT) if n is not None else (size > CTX_FILE_LIMIT)
    if long_:
        age = last_request_age(sid)
        if age is not None and age < CACHE_WARM:   # 缓存还热：续用比开新会话便宜，不交接
            log(f"{sid[:8]} 上下文长但 {age / 60:.0f} 分钟前刚用过（缓存期内），不交接")
            return False, n, size
    return long_, n, size


def handoff_note(a, t):
    """接力说明（脚本规则拼，不让旧会话再跑一轮）：任务、目录、最后结论、提到的交接文档、旧记录路径。"""
    sid = a["sessionId"]
    p = transcript(sid) or ""
    last = mask(last_text(sid, 1500)).strip()
    docs = []
    if p:
        with open(p, "rb") as f:
            f.seek(max(0, os.path.getsize(p) - 800_000))
            tail = f.read().decode("utf-8", "replace")
        for m in re.findall(r"(/(?:Users|Volumes|home|srv|opt|mnt)/[^\s\"'`)）,，]*?(?:交接|handover|handoff|plans/|reports/)[^\s\"'`)）,，]*?\.md)", tail):
            if m not in docs and os.path.exists(m):
                docs.append(m)
    name = t.get("alias") or a.get("name") or a["id"]
    return ("【接力说明】你接手的是一个已有任务：原会话上下文太长（为节省额度换新会话），不要去 resume 它。\n"
            f"- 任务：{name}" + (f"（{t.get('summary')}）" if t.get("summary") else "") + "\n"
            f"- 工作目录：{a.get('cwd')}\n"
            + ("- 交接/计划文档（先读这些）：\n" + "\n".join(f"  - {d}" for d in docs[-5:]) + "\n" if docs else "")
            + f"- 旧会话记录：{p}（很大，**不要整份读**；需要细节时用 grep 按关键词查几行）\n"
            + (f"- 旧会话最后的输出：\n<<<\n{last}\n>>>\n" if last else "")
            + "- 接手后先把当前状态、已做的决定、下一步写进交接文档（仓库里 docs/plans/…-交接.md，"
              f"没有仓库就 {CFG.DEFAULT_CWD}/reports/<任务名>-交接.md），以后每次汇报结论时更新它。\n\n")


def handoff(a, t, text, chat, msg, thread):
    """开新会话接手：tg-run.py new（同目录、同话题），停掉旧会话，任务表改挂到新会话。返回 (ok, 说明, 新 agent)。"""
    n, size = ctx_size(a["sessionId"])
    name = re.sub(r"[^\w.-]", "-", t.get("alias") or a.get("name") or a["id"])[:50]
    body = handoff_note(a, t) + "【用户新消息】\n" + text + reply_howto(chat, msg, thread, name)
    args = [sys.executable, str(TG_RUN), "new", "--chat", str(chat), "--msg", str(msg), "--name", name,
            "--cwd", a.get("cwd") or str(CFG.DEFAULT_CWD),
            "--summary", f"接力：{(t.get('summary') or name)[:40]}"]
    if thread:
        args += ["--thread", str(thread)]
    try:
        r = sh(args + ["-"], input=body, timeout=180)
    except subprocess.TimeoutExpired:
        return False, "开新会话超时", None
    m = re.search(r"\b([0-9a-f]{8}) ", r.stdout or "")
    if r.returncode != 0 or not m:
        return False, ((r.stdout or "") + (r.stderr or ""))[-300:], None
    new = find_agent(agents(), m.group(1))
    if a.get("pid"):
        sh([CLAUDE, "stop", a["id"]], timeout=40)
    if new:
        old_sid = a["sessionId"]

        def upd(tt):
            cur = tt.pop(old_sid, None) or dict(t)
            cur.setdefault("chat", chat)
            if thread and not cur.get("thread"):
                cur["thread"] = thread
            cur["prev_sids"] = (cur.get("prev_sids") or []) + [old_sid]
            cur.update(sid=new["sessionId"], short=new.get("id"), name=new.get("name"), handoff_from=old_sid,
                       closed=False)
            cur.setdefault("alias", t.get("alias") or a.get("name"))
            tt[new["sessionId"]] = cur
        tasks_update(upd)
    k = f"{n // 1000}k token" if n else f"{size // 2 ** 20}MB 记录"
    log(f"接力：{a.get('name')} ({a['id']}, {k}) → 新会话 {m.group(1)}")
    return True, f"已用新会话接手（旧会话上下文约 {k}，过长，已节省额度）", new


def deliver(a, text, chat, msg, thread):
    """送达会话：没在跑 → tg-run.py resume；在跑 → 用一个无状态的 claude -p 调 SendMessage。返回 (ok, 说明)。"""
    name = a.get("name") or a["id"]
    body = text + reply_howto(chat, msg, thread, name)
    if DRY:
        with open(HERE / "dry.log", "a") as f:
            f.write(json.dumps({"deliver": name, "running": running(a), "thread": thread, "body": body[:300]},
                               ensure_ascii=False) + "\n")
        return True, "dry"
    # 上下文闸门：不在忙、也不是长期监视（no_autostop）的旧会话，太长就换新会话接力，不再 resume/唤醒它
    t = next((v for k, v in load_json(TASKS, {}).items()
              if k == a["sessionId"] or a["sessionId"] in (v.get("prev_sids") or [])), {})
    if a.get("status") != "busy" and not t.get("no_autostop") and not t.get("no_handoff"):
        long_, n, size = too_long(a["sessionId"])
        if long_:
            ok, info, _ = handoff(a, t, text, chat, msg, thread)
            if ok:
                return True, info
            log(f"接力失败，照常送达：{info}"[:200])
    if not running(a):
        args = [sys.executable, str(TG_RUN), "resume", "--chat", str(chat), "--msg", str(msg),
                "--session", a["sessionId"], "--name", re.sub(r"[^\w.-]", "-", name)[:60],
                "--summary", mask(text[:60])]
        if thread:
            args += ["--thread", str(thread)]
        try:
            r = sh(args + ["-"], input=body, timeout=180)
        except subprocess.TimeoutExpired:
            return False, "tg-run.py resume 超时"
        out = (r.stdout + r.stderr).strip()
        if r.returncode == 0:
            m = re.search(r"\b([0-9a-f]{8}) ", r.stdout)
            if m:
                rekey(a["sessionId"], m.group(1))
        return r.returncode == 0, ("已唤起 " + out[-80:]) if r.returncode == 0 else out[-300:]

    prompt = (f"只做一件事：用 SendMessage 把下面 === 之间的文字原样发给后台会话「{name}」"
              f"（ListAgents 里对不上名字就用 id {a['id']} 或 session {a['sessionId']} 找）。"
              "不要做别的，不要回复 Telegram。成功输出 OK，失败输出原因。\n===\n" + body + "\n===")
    # 权限模式必须和目标会话同类（TG 会话都是 bypassPermissions），否则消息会被扣留待审批、不交给会话
    # （2026-12-01 消息 483–485 就这样丢了）。危险工具一律禁用，只留 SendMessage/ListAgents/ToolSearch 能干活。
    remote = (f"cd ~ && {CLAUDE} -p --model sonnet --no-session-persistence --permission-mode bypassPermissions "
              f"--disallowedTools Bash,Edit,Write,NotebookEdit,Agent,WebFetch,WebSearch,Read,Glob,Grep "
              f"--output-format json")
    try:
        r = subprocess.run(SSH + [remote], input=prompt, capture_output=True, text=True, timeout=240)
    except subprocess.TimeoutExpired:
        return False, "SendMessage 送达超时"
    try:
        out = json.loads(r.stdout)
        res, err = str(out.get("result", "")), out.get("is_error", False)
    except json.JSONDecodeError:
        res, err = r.stdout[-300:] + r.stderr[-200:], True
    ok = r.returncode == 0 and not err and "OK" in res
    log(f"SendMessage 送达 {name} ok={ok} {res[:200]!r}")
    if not ok:
        return False, res[:300]
    started, why = wait_started(a)
    log(f"送达后 {name} {'已开始处理' if started else '没开始处理：' + why}")
    if started:
        return True, "已送达，它已开始处理"
    # 没开始处理（空闲没醒、卡在确认上）：停掉再 resume 带上这条消息，保证有人处理（对话保留，分叉由 follow_forks 跟上）
    st = sh([CLAUDE, "stop", a["id"]], timeout=40)
    log(f"{name} 没开始处理（{why}），stop rc={st.returncode}，改用 resume")
    a2 = dict(a, pid=None)
    ok2, info2 = deliver(a2, text, chat, msg, thread)
    return ok2, f"它没开始处理（{why}），已停掉重新唤起：{info2}"


START_WAIT = 60


def wait_started(a):
    """SendMessage 后确认目标真的开始处理：状态变 busy，或会话记录里出现这条之后的新内容。"""
    p0 = transcript(a["sessionId"])
    m0 = os.path.getmtime(p0) if p0 else 0
    end = time.time() + START_WAIT
    why = "没有动静"
    while time.time() < end:
        time.sleep(5)
        try:
            n = find_agent(agents(), a["sessionId"]) or {}
        except Exception:
            continue
        if n.get("status") == "waiting":
            why = f"在等{n.get('waitingFor') or '确认'}"
        if n.get("status") == "busy":
            return True, ""
        p = transcript(a["sessionId"])
        if p and os.path.getmtime(p) > m0 + 1 and n.get("status") != "waiting":
            return True, ""
    return False, why


def cmd_deliver(sid, chat, msg, thread, text):
    for k, v in load_json(TASKS, {}).items():   # resume 分叉后旧 id → 任务当前的 session id
        if sid in (v.get("prev_sids") or []):
            sid = k
    ags = agents()
    a = find_agent(ags, sid)
    if not a:
        print("找不到会话", file=sys.stderr)
        sys.exit(2)
    t = load_json(TASKS, {}).get(a["sessionId"]) or {}
    if t.get("closed") and t.get("thread"):
        try:
            api("reopenForumTopic", chat_id=chat, message_thread_id=t["thread"])
        except Exception as e:
            log(f"重开话题失败 {scrub(e)!r}"[:200])
    head = f"会话：{esc(a.get('name'))}\n"
    rid = None
    for _ in range(8):   # 入队时的「📨 收到」是异步发的，稍等它，免得出两条
        if receipt_get(chat, msg):
            break
        time.sleep(0.5)
    try:   # 接收提示（消息 485）：先马上回一句，送达结果出来后改进同一条；话题里之后它变成每分钟更新的「进行中」消息
        if QUIET_RECEIPT and not receipt_get(chat, msg):
            receipt_set(chat, msg, None, lazy_thread=thread or 0)
        rid = receipt_edit(chat, msg, head + f"📨 收到，正在交给 <code>{esc(a.get('name'))}</code>…") or \
            send(chat, head + f"📨 收到，正在交给 <code>{esc(a.get('name'))}</code>…", reply_to=msg, thread=thread)["message_id"]
    except Exception as e:
        log(f"接收提示失败 {scrub(e)!r}"[:200])
    since = time.time() - 2
    ok, info = deliver(a, text, chat, msg, thread)
    print(info)
    if rid == -1:   # lazy：不改消息，只起首行监视
        if ok:
            spawn_firstline(chat, msg, a["sessionId"], since)
    elif rid:
        try:
            api("editMessageText", chat_id=chat, message_id=rid, parse_mode="HTML",
                text=head + (f"📨 收到，已交给 <code>{esc(a.get('name'))}</code>：{esc(info)}。" if ok else f"⚠️ 没送到：{esc(info)}"))
        except Exception as e:
            log(f"改接收提示失败 {scrub(e)!r}"[:200])
        if ok:
            spawn_firstline(chat, msg, a["sessionId"], since)
        if False:   # 回执不再变成进行中消息（状态放在底部消息末尾，消息 512）
            def setlive(t, mid=rid):
                for k, v in t.items():
                    if v.get("thread") == thread and v.get("chat") == chat:
                        if v.get("live_mid") and v["live_mid"] != mid:
                            try:
                                api("deleteMessage", chat_id=chat, message_id=v["live_mid"])
                            except Exception:
                                pass
                        v["live_mid"], v["live_text"] = mid, None
            tasks_update(setlive)
    if ok:
        append_route({"msg_id": msg, "chat": chat, "time": time.strftime("%Y-%m-%d %H:%M"), "action": "topic",
                      "target": a.get("name"), "session_id": a["sessionId"], "thread": thread,
                      "cwd": a.get("cwd"), "summary": mask(text.splitlines()[0][:60] if text else ""), "ack": True})
        def upd(t):
            for k, v in t.items():   # resume 后可能已改挂到新 session id
                if k == sid or sid in (v.get("prev_sids") or []):
                    v["last_msg"] = msg
                    v["closed"] = False
        tasks_update(upd)
    sys.exit(0 if ok else 1)


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    cmd, rest = sys.argv[1], sys.argv[2:]

    def opt(k, cast=str, default=None):
        return cast(rest[rest.index(k) + 1]) if k in rest else default
    try:
        if cmd == "refresh":
            cmd_refresh()
        elif cmd == "after":
            cmd_after(opt("--msgs"), opt("--from", int, 0), opt("--t0", float))
            cmd_refresh()
        elif cmd == "tasks":
            cmd_tasks(opt("--chat", int), opt("--msg", int), opt("--thread", int), "--done" in rest)
        elif cmd == "cb":
            cmd_cb(json.loads(rest[0]))
        elif cmd == "live":
            cmd_live()
        elif cmd == "ctx":
            a = find_agent(agents(), rest[0])
            long_, n, size = too_long(a["sessionId"])
            print(json.dumps({"name": a.get("name"), "sid": a["sessionId"], "tokens": n, "bytes": size, "long": long_,
                              "busy": a.get("status") == "busy"}, ensure_ascii=False))
        elif cmd == "firstline":
            cmd_firstline(opt("--chat", int), opt("--msg", int), opt("--sid"), opt("--since", float))
        elif cmd == "receipt-move":
            cmd_receipt_move(opt("--chat", int), opt("--msg", int), opt("--to", int), sys.stdin.read())
        elif cmd == "receipt-note":
            receipt_edit(opt("--chat", int), opt("--msg", int), opt("--text"))
        elif cmd == "receipt":
            cmd_receipt(opt("--chat", int), opt("--msg", int), opt("--thread", int))
        elif cmd == "topicname":
            cmd_topicname(opt("--chat", int), opt("--thread", int), opt("--name"))
        elif cmd == "deliver":
            cmd_deliver(opt("--sid"), opt("--chat", int), opt("--msg", int), opt("--thread", int), sys.stdin.read())
        else:
            sys.exit(__doc__)
    except SystemExit:
        raise
    except Exception as e:
        log(f"{cmd} 出错 {scrub(repr(e))}"[:400])
        sys.exit(1)


if __name__ == "__main__":
    main()
