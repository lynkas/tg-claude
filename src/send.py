#!/usr/bin/env python3
"""把文字/文件发到常用的 Telegram bot + 频道（默认 env 文件里 TG_CHAT_ID 指的群）。只用标准库。

配置：读 tg-claude 配置里 telegram.env_file 的 TG_BOT_TOKEN、TG_CHAT_ID（只解析不执行；没有 TG_CHAT_ID 时用配置里第一个调度群）；
      环境变量 TG_ENV_FILE 可换文件，TG_BOT_TOKEN / TG_CHAT_ID 环境变量优先。

用法：
  send.py "消息文字"                 # 纯文本
  echo "..." | send.py               # 从 stdin 读
  send.py --text-file report.txt     # 从文件读正文
  默认把 Markdown 子集转成 Telegram HTML：`行内代码`、```代码块```、**粗体**、# 标题行（→粗体）、单独一行 ---（→分隔线）；
  Telegram 报解析错误时自动用纯文本重发该段。--plain 关闭转换，原样发纯文本。
  send.py --html "<b>粗体</b>"       # 自己写 HTML（不转换、不自动分段，超长报错）
  send.py --file a.log  [--caption 说明]   # 作为文件发送
  send.py --photo a.png [--caption 说明]   # 作为图片发送
  选项：--tag dsh（正文前加 #dsh；--tag claude 已废弃，静默忽略，2026-12-03 消息 1583）
        --silent（静默，不响铃）  --notify（强制响铃）  --preview（开链接预览）  --dry-run
        响铃规则：tg-claude 新群（footer.CHATS）默认静音，只有带「结论」小标题的（--- 后 **结论**）
                  或加 --notify 的才响铃（有页脚时由正文那条响，页脚静音）；其他群照旧默认响铃。
        --reply-to <message_id>（回复某条消息；发送成功后给那条消息打 👌 表示已答复）
        --thread <话题id>（发到群里的某个话题；也可用环境变量 TG_THREAD_ID。都没给时，
                           若 --reply-to 的消息属于 tg-claude 的某个任务话题（状态目录的 tasks.json），自动发到那个话题）
        --react <emoji|none>（配合 --reply-to 换掉默认的 👌，如提问时用 🤔；none 不打。
                              tg-claude 新群（footer.CHATS）一律不打 reaction，此参数被忽略。
                              只能用 Telegram 规定的 reaction emoji，没有 ✅）
纯文本超过 4096 字符自动按行分段发送。成功打印 message_id，失败非 0 退出。
"""
import argparse, html, json, mimetypes, os, re, sys, time, uuid, urllib.parse, urllib.request
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tgconf as CFG

LIMIT = 4096
MD_LIMIT = 3500   # 转换前按源文本分段的上限（转义、标签会让长度变长）


class ParseError(Exception):
    pass


def _inline(t):
    """非代码块文本：`code` → <code>，**粗体** → <b>，其余转义。"""
    out = []
    for k, seg in enumerate(re.split(r"(`[^`\n]+`)", t)):
        if k % 2:
            out.append(f"<code>{html.escape(seg[1:-1], quote=False)}</code>")
        else:
            e = html.escape(seg, quote=False)
            out.append(re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"<b>\1</b>", e))
    return "".join(out)


def md_to_html(text):
    """Markdown 子集 → Telegram HTML。「#标签」（# 后无空格）不算标题，保持原样。"""
    out = []
    for k, seg in enumerate(re.split(r"(```[^\n]*\n.*?```)", text, flags=re.S)):
        if k % 2:
            m = re.match(r"```([\w+-]*)[^\n]*\n(.*?)\n?```", seg, re.S)
            lang, body = m.group(1), html.escape(m.group(2), quote=False)
            out.append(f'<pre><code class="language-{lang}">{body}</code></pre>' if lang else f"<pre>{body}</pre>")
            continue
        lines = []
        for line in seg.split("\n"):
            h = re.match(r"\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", line)
            if re.fullmatch(r"\s*(-{3,}|—{2,}|─{3,}|_{3,})\s*", line):
                lines.append("──────────")
            elif h:
                inner = re.sub(r"\*\*(.+?)\*\*", r"\1", h.group(1))   # 标题里再写 ** 不重复加粗
                lines.append(f"<b>{_inline(inner)}</b>")
            else:
                lines.append(_inline(line))
        out.append("\n".join(lines))
    return "".join(out)


def md_chunks(text):
    """按行分段，尽量不在 ``` 代码块中间切。"""
    out, cur, in_code = [], "", False
    for line in text.splitlines(keepends=True):
        if len(cur) + len(line) > MD_LIMIT and cur and not in_code:
            out.append(cur); cur = ""
        elif len(cur) + len(line) > LIMIT - 200 and cur:   # 代码块太长，只好切
            out.append(cur); cur = ""
        if line.lstrip().startswith("```"):
            in_code = not in_code
        cur += line
    if cur.strip():
        out.append(cur)
    return [c for part in out for c in (chunks(part) if len(part) > MD_LIMIT else [part])]


def load_conf():
    env_file = CFG.ENV_FILE
    conf = CFG.read_env()
    bot = os.environ.get("TG_BOT_TOKEN") or conf.get("TG_BOT_TOKEN")
    chat = os.environ.get("TG_CHAT_ID") or conf.get("TG_CHAT_ID") or (str(CFG.MAIN_CHAT) if CFG.MAIN_CHAT else "")   # 默认：配置里第一个调度群
    if not bot or not chat:
        sys.exit(f"错误：缺 TG_BOT_TOKEN 或 TG_CHAT_ID（查看 {env_file}）")
    return bot, chat


def call(bot, method, fields, file_field=None, soft=False):
    url = f"{CFG.API_BASE}/bot{bot}/{method}"
    if file_field:
        name, path = file_field
        boundary = uuid.uuid4().hex
        parts = []
        for k, v in fields.items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{path.name}"\r\n'
                     f'Content-Type: {ctype}\r\n\r\n'.encode() + path.read_bytes() + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(url, data=b"".join(parts),
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    else:
        req = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode())
    for attempt in range(6):   # 429 限流（连发图片常见）：按 retry_after 等了重发，不直接退出（消息 673）
        try:
            with urllib.request.urlopen(req, timeout=180 if file_field else 60) as r:
                resp = json.load(r)
        except urllib.error.HTTPError as e:
            resp = json.load(e)
        except (TimeoutError, urllib.error.URLError, OSError) as e:
            sys.exit(f"Telegram 请求失败（网络/超时，可能已送达也可能没送达，先去群里看一眼再重试）：{e}")
        if resp.get("error_code") != 429 or attempt == 5:
            break
        wait = min(int((resp.get("parameters") or {}).get("retry_after") or 5), 300) + 1
        print(f"Telegram 限流，{wait} 秒后重发（第 {attempt + 1} 次）", file=sys.stderr)
        time.sleep(wait)
    if not resp.get("ok"):
        if soft and "parse" in str(resp.get("description", "")).lower():
            raise ParseError(resp.get("description"))
        sys.exit(f"Telegram 发送失败：{resp.get('description', resp)}")
    if method.startswith("send"):   # 落在任务目录（看板）话题里的，登记到点删除
        fm = footer_mod()
        if fm and hasattr(fm, "note_sent"):
            fm.note_sent(fields.get("chat_id"), resp["result"])
    return resp["result"]


def chunks(text):
    out, cur = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > LIMIT:  # 单行超长硬切
            if cur:
                out.append(cur); cur = ""
            out.append(line[:LIMIT]); line = line[LIMIT:]
        if len(cur) + len(line) > LIMIT:
            out.append(cur); cur = ""
        cur += line
    if cur.strip():
        out.append(cur)
    return out


def main():
    p = argparse.ArgumentParser(description="发送到常用 Telegram 频道")
    p.add_argument("text", nargs="*")
    p.add_argument("--text-file")
    p.add_argument("--file", help="作为文件（sendDocument）发送")
    p.add_argument("--photo", help="作为图片（sendPhoto）发送")
    p.add_argument("--caption", default="")
    p.add_argument("--html", action="store_true", help="parse_mode=HTML（自己写 HTML）")
    p.add_argument("--plain", action="store_true", help="不做 Markdown → HTML 转换，原样发纯文本")
    p.add_argument("--markdown", action="store_true", help="parse_mode=MarkdownV2")
    p.add_argument("--tag", help="正文/说明前加 #标签")
    p.add_argument("--silent", action="store_true", help="静默发送（不响铃）")
    p.add_argument("--notify", action="store_true", help="强制响铃（tg-claude 新群默认只有带「结论」的才响）")
    p.add_argument("--preview", action="store_true", help="开启链接预览")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--reply-to", type=int, help="作为对该 message_id 的回复发送（原消息不在也照发）")
    p.add_argument("--thread", type=int, help="话题 id（message_thread_id）；默认取环境变量 TG_THREAD_ID")
    p.add_argument("--react", default="👌", help="--reply-to 时给原消息打的 reaction，none 不打（默认 👌）")
    a = p.parse_args()

    bot, chat = load_conf()
    if a.tag and a.tag.lstrip("#").lower() == "claude":
        a.tag = None   # #claude 标签已废弃（消息 1583）：识别靠「会话：」行和 reply_to 路由
    quiet_chat = in_tg_chats(chat)   # tg-claude 新群：确认性消息一律静音，只有结论/提问响铃
    base = {"chat_id": chat}
    thread = a.thread or (int(os.environ["TG_THREAD_ID"]) if os.environ.get("TG_THREAD_ID", "").strip().isdigit() else None)
    if not thread and a.reply_to:
        thread = task_thread(chat, a.reply_to)
    if thread:
        base["message_thread_id"] = str(thread)
    if a.reply_to:   # 原消息在 General、发到话题时也行：Telegram 显示成引用原消息（2026-12-01 实测）
        base["reply_parameters"] = json.dumps({"message_id": a.reply_to, "allow_sending_without_reply": True})
    if a.silent:
        base["disable_notification"] = "true"
    mode = "HTML" if a.html else "MarkdownV2" if a.markdown else None
    if mode:
        base["parse_mode"] = mode
    auto = not (mode or a.plain)   # 默认：Markdown 子集 → HTML
    tag = f"#{a.tag.lstrip('#')}\n" if a.tag else ""

    media = a.file or a.photo
    if media:
        path = Path(media).expanduser()
        if not path.is_file():
            sys.exit(f"错误：找不到文件 {path}")
        caption = tag + (a.caption or " ".join(a.text))
        if len(caption) > 1024:
            sys.exit("错误：caption 超过 1024 字符")
        fields = dict(base, **({"caption": caption} if caption.strip() else {}))
        if quiet_chat and not a.notify and not has_conclusion(caption):
            fields["disable_notification"] = "true"
        method, field = ("sendPhoto", "photo") if a.photo else ("sendDocument", "document")
        if a.dry_run:
            print(f"[dry-run] {method} {path} caption={caption!r}"); return
        if auto and caption.strip():
            try:
                print(call(bot, method, dict(fields, caption=md_to_html(caption), parse_mode="HTML"),
                           (field, path), soft=True)["message_id"])
                bump_footer(bot, chat, thread, None, auto, None)
                react(bot, chat, a); return
            except ParseError as e:
                print(f"（格式解析失败，改发纯文本：{e}）", file=sys.stderr)
        print(call(bot, method, fields, (field, path))["message_id"])
        bump_footer(bot, chat, thread, None, auto, None)
        react(bot, chat, a); return

    footer_md = None
    if a.text_file:
        text = Path(a.text_file).expanduser().read_text()
    elif a.text:
        text = " ".join(a.text)
    elif not sys.stdin.isatty():
        text = sys.stdin.read()
    else:
        sys.exit("错误：没有要发送的内容")
    text = tag + text
    if not text.strip():
        sys.exit("错误：内容为空")
    fmod = footer_mod()
    session = None
    if fmod and not mode and fmod.enabled(chat, thread):   # 末尾「--- + 任务/结论」块拆出来单独当页脚
        body, foot = fmod.split(text)
        if foot:
            session = fmod.session_of(body)
            footer_md = fmod.footer_text(foot, session, a.tag.lstrip("#") if a.tag else None)
            tagline = f"#{a.tag.lstrip('#')}" if a.tag else None
            rest = "\n".join(l for l in body.splitlines() if l.strip() and l.strip() != tagline
                             and not fmod.SESSION.match(l))
            text = body if rest.strip() else ""
    ring = not a.silent and (a.notify or not quiet_chat or has_conclusion(text) or has_conclusion(footer_md))
    if not ring:
        base["disable_notification"] = "true"
    if mode:
        if len(text) > LIMIT:
            sys.exit(f"错误：带格式的消息超过 {LIMIT} 字符，请拆开或改用纯文本/--file")
        parts = [text]
    elif not text.strip():
        parts = []   # 只有页脚
    elif auto:
        parts = md_chunks(text)
    else:
        parts = chunks(text)
    if not a.preview:
        base["link_preview_options"] = json.dumps({"is_disabled": True})
    for i, part in enumerate(parts, 1):
        if a.dry_run:
            print(f"[dry-run] 第 {i}/{len(parts)} 段，{len(part)} 字符" + (f"\n{md_to_html(part)}" if auto else ""))
            continue
        if auto:
            try:
                h = md_to_html(part)
                if len(h) > LIMIT:
                    raise ParseError("转换后超过 4096 字符")
                print(call(bot, "sendMessage", dict(base, text=h, parse_mode="HTML"), soft=True)["message_id"])
                continue
            except ParseError as e:
                print(f"（第 {i} 段格式解析失败，改发纯文本：{e}）", file=sys.stderr)
            except Exception as e:   # 转换本身出错
                print(f"（第 {i} 段格式转换出错，改发纯文本：{e!r}）", file=sys.stderr)
        for c in chunks(part):
            print(call(bot, "sendMessage", dict(base, text=c))["message_id"])
    if a.dry_run:
        if footer_md:
            print(f"[dry-run] 页脚：\n{footer_md}")
        return
    bump_footer(bot, chat, thread, footer_md, auto, session, notify=not text.strip() and ring)
    react(bot, chat, a)


_FOOTER = []


def footer_mod():
    """同目录的 footer.py（页脚：任务+结论单独成条、只留最新一份）。不在就返回 None，照常发。"""
    if _FOOTER:
        return _FOOTER[0]
    _FOOTER.append(_load_footer())
    return _FOOTER[0]


def _load_footer():
    try:
        import importlib.util
        p = CFG.CODE_DIR / "footer.py"
        if not p.is_file():
            return None
        spec = importlib.util.spec_from_file_location("tg_footer", p)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m
    except Exception as e:
        print(f"（footer.py 加载失败，不处理页脚：{e!r}）", file=sys.stderr)
        return None


def bump_footer(bot, chat, thread, footer_md, auto, session, notify=False):
    fmod = footer_mod()
    if not fmod:
        return

    def api(method, fields):
        try:
            return call(bot, method, fields, soft=True)
        except (SystemExit, ParseError) as e:
            raise RuntimeError(str(e))
    new = None
    if footer_md:
        new = {"text": md_to_html(footer_md) if auto else footer_md, "parse_mode": "HTML" if auto else None,
               "session": session, "notify": notify}
    mid = fmod.bump(chat, thread, api, new)
    if mid:
        print(f"（页脚 {mid}）", file=sys.stderr)


CONCL = re.compile(r"^\s*(?:#{1,6}\s*)?(?:\*\*\s*结论\s*[:：]?\s*\*\*|结论\s*(?:[:：]|$))", re.M)


def has_conclusion(text):
    """有「结论」小标题（行首 **结论** / # 结论 / 结论：）= 这是结论或要用户回答的问题，该响铃。"""
    return bool(text) and bool(CONCL.search(text))


def in_tg_chats(chat):
    fm = footer_mod()
    try:
        return bool(fm) and int(chat) in getattr(fm, "CHATS", set())
    except (TypeError, ValueError):
        return False


def task_thread(chat, msg_id):
    """tg-claude 的任务表里，这条消息（任务的原消息或转给它的消息）所属任务的话题 id。查不到返回 None。"""
    try:
        tasks = json.loads((CFG.STATE_DIR / "tasks.json").read_text())
        for t in tasks.values():
            if str(t.get("chat")) == str(chat) and t.get("thread") and (
                    t.get("msg_id") == msg_id or msg_id in (t.get("msgs") or [])):
                return t["thread"]
    except Exception:
        pass
    return None


def react(bot, chat, a):
    """回复发出后给原消息打 reaction；失败只在 stderr 提示，不算发送失败。"""
    if not a.reply_to or a.react.lower() == "none":
        return
    fm = footer_mod()
    if fm and str(chat).lstrip("-").isdigit() and int(chat) in getattr(fm, "CHATS", set()):
        return   # tg-claude 新群不打 reaction（2026-12-01 消息 517）；--react 参数照收不报错
    try:
        call(bot, "setMessageReaction", {"chat_id": chat, "message_id": a.reply_to,
             "reaction": json.dumps([{"type": "emoji", "emoji": a.react}])})
    except SystemExit as e:
        print(f"（reaction 没打上：{e}）", file=sys.stderr)


if __name__ == "__main__":
    main()
