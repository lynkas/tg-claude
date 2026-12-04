"""「任务 + 结论」页脚：单独成一条、每个聊天（话题）只留最新一份、总在最底部（2026-12-01 消息 470）。只用标准库。

send.py、board.py、tg-hook.py 发消息后都调 bump()（2026-12-01 消息 765 改为合并、延后，避免页脚一直跳）：
  - 这次有内容不同的新页脚 → 删旧发新（30 秒内刚发过页脚则挂起，合并到 flush 再发）；
  - 没有新页脚/内容相同 → 只标记，board.py refresh 每分钟调 flush()，安静 60 秒后才移到底部一次；General 里不移动。
页脚 message_id 记在 footers.json（键 "chat:thread"，General 的 thread 记 0）；删除失败（已删、过期、超时）只记日志。
新页脚的 message_id 也写进 routes.jsonl（action=footer，带会话名/session_id），用户回复页脚时 poll.py 按它送达。
调用方传 call(method, fields) → result（失败抛异常），本模块不碰 token。
"""
import fcntl, json, os, re, time
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tgconf as CFG

HERE = CFG.STATE_DIR
STATE = HERE / "footers.json"
ROUTES = HERE / "routes.jsonl"
TASKS = HERE / "tasks.json"
BOARD = HERE / "board.json"
LOG = HERE / "poll.log"
CHATS = CFG.DISPATCH_CHATS

SEP = re.compile(r"^\s*(-{3,}|—{2,}|─{3,}|_{3,})\s*$")
HEAD = re.compile(r"^\s*(?:#{1,6}\s*)?(?:\*\*)?\s*(任务|结论)\s*(?:\*\*)?\s*[:：]?\s*(?:\*\*)?")
SESSION = re.compile(r"^\s*会话：\s*(\S.*?)\s*$", re.M)   # 会话名可以带空格（如 tg-claude forum topics）


def _log(msg):
    try:
        with open(LOG, "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + "[footer] " + msg + "\n")
    except OSError:
        pass


def split(text):
    """正文 → (正文部分, 页脚部分或 None)。页脚 = 最后一条分隔线之后、含「任务」或「结论」小标题的块。
    返回的页脚不含分隔线；正文去掉末尾空白。没有这样的块返回 (text, None)。"""
    lines = (text or "").split("\n")
    in_code = False
    last_sep = None
    for k, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            in_code = not in_code
        elif not in_code and SEP.match(line):
            last_sep = k
    if last_sep is None:
        return text, None
    tail = lines[last_sep + 1:]
    if not any(HEAD.match(l) for l in tail) or not "".join(tail).strip():
        return text, None
    return "\n".join(lines[:last_sep]).rstrip(), "\n".join(tail).strip()


def session_of(text):
    m = SESSION.search("\n".join((text or "").splitlines()[:4]))
    return m.group(1) if m else None


def _key(chat, thread):
    return f"{int(chat)}:{int(thread or 0)}"


class _Lock:
    def __enter__(self):
        self.f = open(HERE / ".footer.lock", "w")
        fcntl.flock(self.f, fcntl.LOCK_EX)

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def _load():
    try:
        return json.loads(STATE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save(d):
    tmp = STATE.with_name(STATE.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1))
    tmp.replace(STATE)


def _sid_for(chat, thread, name):
    try:
        tasks = json.loads(TASKS.read_text())
    except Exception:
        return None
    best = None
    for sid, t in tasks.items():
        if t.get("chat") != chat:
            continue
        if thread and t.get("thread") == thread:
            return sid
        if name and t.get("name") == name:
            best = sid
    return best


def _board_thread(chat):
    try:
        b = json.loads(BOARD.read_text())
        return b.get("thread") if chat == CFG.MAIN_CHAT else None
    except Exception:
        return None


def enabled(chat, thread=None):
    try:
        chat = int(chat)
    except (TypeError, ValueError):
        return False
    return chat in CHATS and not (thread and thread == _board_thread(chat))   # 看板话题里不放页脚


QUIET = 60        # 秒：被别的消息顶上去的页脚，这么久没有新消息才移回底部（消息 765：连发时不再每条都删了重发）
NEW_GAP = 30      # 秒：上一次发页脚不到这么久又来新页脚 → 先挂起合并，到点只发最后一份
GENERAL_MOVE = False   # General（thread 0）里的页脚被顶上去不移动，只在内容变了时换新


def bump(chat, thread, call, new=None):
    """在 chat+thread 发完一条消息后调用。new = {"text":…, "parse_mode": "HTML"|None, "session": 名}（这次的新页脚）或 None。
    只在内容真变化时立刻换新（且距上次发页脚 ≥ NEW_GAP）；其余情况只记「待处理」，由 flush()（board.py refresh 每分钟调）
    在安静 QUIET 秒后合并成一次删旧发新。返回立刻发出的新页脚 message_id，挂起/不处理时 None。任何错误只记日志。"""
    if not enabled(chat, thread):
        return None
    chat, thread = int(chat), int(thread or 0)
    try:
        with _Lock():
            d = _load()
            k = _key(chat, thread)
            old = d.get(k) or {}
            now = time.time()
            if new and new.get("text") and new.get("text") != old.get("text"):
                if old.get("message_id") and now - (old.get("time") or 0) < NEW_GAP:
                    old = dict(old, pending_new={kk: new.get(kk) for kk in ("text", "parse_mode", "session", "notify")},
                               dirty_at=now)
                    d[k] = old
                    _save(d)
                    _log(f"页脚 {k} 刚发过，新页脚挂起合并")
                    return None
                return _send(d, k, chat, thread, call, dict(new, status=old.get("status")), old)
            if not old.get("message_id"):
                return None
            if thread or GENERAL_MOVE or old.get("pending_new"):
                d[k] = dict(old, dirty_at=now)   # 同内容/无页脚的消息：只标记，安静后再移到底部
                _save(d)
            return None
    except Exception as e:
        _log(f"页脚处理失败 {chat}:{thread}：{str(e)[:200]}")
        return None


def flush(call, now=None):
    """把安静了 QUIET 秒的待处理页脚合并处理一次：有挂起的新页脚就发它，否则把旧页脚移到底部。返回处理个数。"""
    now = now or time.time()
    n = 0
    with _Lock():
        d = _load()
        for k, old in list(d.items()):
            if not isinstance(old, dict) or not old.get("dirty_at"):
                continue
            pend = old.get("pending_new")
            if pend:   # 挂起的新页脚：距上次发页脚满 NEW_GAP、且 10 秒内没有更新的了才发
                due = now - (old.get("time") or 0) >= NEW_GAP and now - old["dirty_at"] >= 10
            else:      # 只是被顶上去：安静 QUIET 秒再移
                due = now - old["dirty_at"] >= QUIET
            if not due:
                continue
            chat, thread = (int(x) for x in k.split(":"))
            cur = dict(pend or {kk: old.get(kk) for kk in ("text", "parse_mode", "session")}, status=old.get("status"))
            try:
                _send(d, k, chat, thread, call, cur, old, notify=bool(pend and pend.get("notify")))
                n += 1
            except Exception as e:
                _log(f"页脚 flush {k} 失败：{str(e)[:150]}")
    return n


def _send(d, k, chat, thread, call, cur, old, notify=None):
    """先在最底部发 cur，发成功再删旧页脚（消息 777：不留空档、不误删刚发的），写状态和 routes。调用方持锁。返回新 message_id。"""
    if not cur or not (cur.get("text") or cur.get("status")):
        return None
    f = {"chat_id": chat, "text": compose(cur), "link_preview_options": json.dumps({"is_disabled": True})}
    if not (notify if notify is not None else cur.get("notify")):   # 移动/重发不响铃
        f["disable_notification"] = "true"
    if thread:
        f["message_thread_id"] = thread
    if cur.get("parse_mode"):
        f["parse_mode"] = cur["parse_mode"]
    try:
        r = call("sendMessage", f)
    except Exception as e:
        if not cur.get("parse_mode"):
            raise
        _log(f"页脚 HTML 发送失败，改纯文本：{str(e)[:120]}")
        f.pop("parse_mode")
        f["text"] = re.sub(r"<[^>]+>", "", compose(cur))
        r = call("sendMessage", f)
    mid = r["message_id"]
    if old and old.get("message_id") and old["message_id"] != mid:
        try:
            call("deleteMessage", {"chat_id": chat, "message_id": old["message_id"]})
        except Exception as e:
            _log(f"删旧页脚 {k}/{old['message_id']} 失败（忽略）：{str(e)[:120]}")
    d[k] = {"text": cur["text"], "parse_mode": cur.get("parse_mode"), "session": cur.get("session"),
            "status": cur.get("status"), "message_id": mid, "time": time.time()}
    _save(d)
    sid = _sid_for(chat, thread, cur.get("session"))   # 用户回复页脚时 poll.py 按它送达
    rec = {"msg_id": mid, "chat": chat, "time": time.strftime("%Y-%m-%d %H:%M"), "action": "footer",
           "target": cur.get("session") or "", "session_id": sid, "thread": thread or None,
           "summary": "页脚（任务+结论）", "ack": True}
    with open(ROUTES, "a") as fp:
        fp.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return mid


def compose(cur):
    """页脚正文 + 末尾的状态行（进行中/等你，消息 512）。"""
    text, status = cur.get("text") or "", cur.get("status")
    if not status:
        return text
    if not cur.get("parse_mode"):
        status = re.sub(r"<[^>]+>", "", status)
    return (text + "\n\n" + status) if text else status


def set_status(chat, thread, call, status, session=None):
    """把会话状态放进该 chat+thread 最底部那条（页脚）的末尾；没有页脚就单独发一条只有状态的。
    status=None 清掉状态（只有状态的那条直接删掉）。内容没变不调用 Telegram。返回是否有改动。"""
    if not enabled(chat, thread):
        return False
    chat, thread = int(chat), int(thread or 0)
    k = _key(chat, thread)
    with _Lock():
        d = _load()
        cur = d.get(k)
        if (cur or {}).get("status") == status:
            return False
        if cur is None:
            if not status:
                return False
            head = f"会话：{session}" if session else ""   # 不再加 #claude（消息 1583）
            cur = {"text": head, "parse_mode": "HTML", "session": session, "status_only": True}
        cur = dict(cur, status=status)
        mid = cur.get("message_id")
        if not status and cur.get("status_only"):
            if mid:
                try:
                    call("deleteMessage", {"chat_id": chat, "message_id": mid})
                except Exception:
                    pass
            d.pop(k, None)
            _save(d)
            return True
        f = {"chat_id": chat, "text": compose(cur), "link_preview_options": json.dumps({"is_disabled": True})}
        if cur.get("parse_mode"):
            f["parse_mode"] = cur["parse_mode"]
        sent = False
        if mid:
            try:
                call("editMessageText", dict(f, message_id=mid))
                sent = True
            except Exception as e:
                if "not modified" in str(e).lower():
                    sent = True
                elif "retry after" in str(e).lower():
                    raise
        if not sent:
            if thread:
                f["message_thread_id"] = thread
            f["disable_notification"] = "true"
            cur["message_id"] = call("sendMessage", f)["message_id"]
        cur["time"] = time.time()
        d[k] = cur
        _save(d)
        return True


def footer_text(footer_md, session, tag=None):
    """页脚正文（Markdown 源）：#标签 + 会话行 + 任务/结论块。"""
    return (f"#{tag}\n" if tag else "") + (f"会话：{session}\n" if session else "") + footer_md


# ---------- 任务目录（看板）话题：只留看板，其他消息定时清理（2026-12-01 消息 476） ----------

CLEANUP = HERE / "cleanup.json"
CLEAN_DELAY = 180


class _CleanLock(_Lock):
    def __enter__(self):
        self.f = open(HERE / ".clean.lock", "w")
        fcntl.flock(self.f, fcntl.LOCK_EX)


def note_sent(chat, result, delay=CLEAN_DELAY):
    """bot 刚发出的消息若落在看板话题里（且不是看板本身），登记到点删除。result 是 sendXxx 的返回。"""
    try:
        if not isinstance(result, dict):
            return
        th = result.get("message_thread_id") if result.get("is_topic_message") else None
        chat = int(chat)
        if not th or th != _board_thread(chat):
            return
        b = json.loads(BOARD.read_text())
        if result.get("message_id") == b.get("message_id"):
            return
        with _CleanLock():
            try:
                d = json.loads(CLEANUP.read_text())
            except (FileNotFoundError, json.JSONDecodeError):
                d = []
            d.append({"chat": chat, "msg_id": result["message_id"], "due": time.time() + delay, "user": False})
            tmp = CLEANUP.with_name(CLEANUP.name + f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(d[-500:]))
            tmp.replace(CLEANUP)
    except Exception as e:
        _log(f"登记清理失败 {str(e)[:150]}")


def run_cleanup(call, pending_keys, keep_ids=()):
    """删到点的看板话题消息。用户消息要已处理（不在 pending 里）才删；keep_ids（看板消息）永不删。
    返回 (删了几条, 权限错误信息或 None)。"""
    now = time.time()
    perm = None
    n = 0
    with _CleanLock():
        try:
            d = json.loads(CLEANUP.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return 0, None
        keep = []
        for e in d:
            if e["msg_id"] in keep_ids:
                continue
            if e["due"] > now or (e.get("user") and (e["chat"], e["msg_id"]) in pending_keys):
                keep.append(e)
                continue
            try:
                call("deleteMessage", {"chat_id": e["chat"], "message_id": e["msg_id"]})
                n += 1
            except Exception as ex:
                msg = str(ex).lower()
                if "not enough rights" in msg or "rights" in msg and "delete" in msg:
                    perm = str(ex)
                    keep.append(e)
                elif "not found" in msg or "can't be deleted" in msg:
                    pass   # 已经没了 / 删不了：不再试
                else:
                    e["tries"] = e.get("tries", 0) + 1
                    if e["tries"] < 5:
                        keep.append(e)
        tmp = CLEANUP.with_name(CLEANUP.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(keep))
        tmp.replace(CLEANUP)
    if n:
        _log(f"看板话题清理 {n} 条")
    return n, perm
