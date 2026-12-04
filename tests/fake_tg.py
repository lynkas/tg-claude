#!/usr/bin/env python3
"""假 Telegram Bot API：记录所有调用，getUpdates 从 <dir>/updates.json 取一次。只用标准库。
用法：fake_tg.py <端口> <目录>"""
import json, sys, threading, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT, D = int(sys.argv[1]), Path(sys.argv[2])
LOCK, N = threading.Lock(), [1000]


def nid():
    with LOCK:
        N[0] += 1
        return N[0]


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def handle_any(self, body):
        u = urllib.parse.urlparse(self.path)
        parts = u.path.strip("/").split("/")
        method = parts[-1]
        params = dict(urllib.parse.parse_qsl(u.query))
        ctype = self.headers.get("Content-Type", "")
        if body and "x-www-form-urlencoded" in ctype:
            params.update(urllib.parse.parse_qsl(body.decode()))
        elif body and "json" in ctype:
            params.update(json.loads(body))
        elif body:
            params["_multipart_bytes"] = len(body)
        with LOCK, open(D / "calls.jsonl", "a") as f:
            f.write(json.dumps({"method": method, "params": params}, ensure_ascii=False) + "\n")
        res = True
        if method == "getUpdates":
            p = D / "updates.json"
            with LOCK:
                res = json.loads(p.read_text()) if p.exists() else []
                if p.exists():
                    p.unlink()
        elif method == "getMe":
            res = {"id": 1, "is_bot": True, "username": "fake_bot", "can_read_all_group_messages": True}
        elif method == "getWebhookInfo":
            res = {"url": ""}
        elif method == "getChat":
            res = {"id": int(params.get("chat_id", 0)), "type": "supergroup", "title": "fake", "is_forum": True}
        elif method == "getChatMember":
            res = {"status": "administrator", "can_manage_topics": True, "can_delete_messages": True, "can_pin_messages": True}
        elif method in ("sendMessage", "sendDocument", "sendPhoto", "copyMessage", "forwardMessage"):
            res = {"message_id": nid(), "chat": {"id": int(params.get("chat_id", 0) or 0)}, "date": 0,
                   **({"message_thread_id": int(params["message_thread_id"])} if params.get("message_thread_id") else {})}
        elif method == "editMessageText":
            res = {"message_id": int(params.get("message_id", 0) or 0)}
        elif method == "createForumTopic":
            res = {"message_thread_id": nid(), "name": params.get("name", "")}
        elif method == "getForumTopicIconStickers":
            res = []
        elif method == "getFile":
            res = {"file_path": "x/file.bin"}
        out = json.dumps({"ok": True, "result": res}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):
        self.handle_any(b"")

    def do_POST(self):
        self.handle_any(self.rfile.read(int(self.headers.get("Content-Length", 0) or 0)))


ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
