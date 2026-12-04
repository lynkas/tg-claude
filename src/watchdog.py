#!/usr/bin/env python3
"""tg-claude 看门狗（launchd <service_label>-watchdog，每 5 分钟跑一次，跑完即退出）。只用标准库。

launchd 的 KeepAlive 只管「进程退出就拉起」，管不了「进程还在但卡住了」。这里补两种情况：
  1. 心跳过期：poll.py 守护进程每轮写 .heartbeat；超过 STALE 秒没更新 → kickstart -k 重启它，并在群里提醒。
  2. 队列卡住：pending.json 里有已到点（不在等退避/额度重置）的消息，超过 STUCK 秒还没处理，且没有调度在跑 → 同上。
提醒有冷却（COOLDOWN），恢复正常后发一条「已恢复」。不读、不打印 bot token（发消息走 send.py）。
整机离线时这里也跑不了；那种情况要靠另一台机器检查心跳。
"""
import fcntl, json, os, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tgconf as CFG

os.environ["TZ"] = CFG.TZ
time.tzset()
HERE = CFG.STATE_DIR
HB = HERE / ".heartbeat"
PENDING = HERE / "pending.json"
STATE = HERE / "state.json"
WD = HERE / "watchdog.json"
LOG = HERE / "poll.log"
SEND = CFG.SEND
CHAT = CFG.MAIN_CHAT
STALE = 5 * 60
STUCK = 20 * 60
COOLDOWN = 60 * 60


def log(msg):
    with open(LOG, "a") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + "[watchdog] " + msg + "\n")


def load(p, d):
    try:
        return json.loads(p.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return d


def tg(text):
    try:
        subprocess.run([sys.executable, str(SEND), "--notify", "会话：tg-dispatch\n" + text],
                       capture_output=True, timeout=60, env=dict(os.environ, TG_CHAT_ID=str(CHAT)))
    except Exception as e:
        log(f"发 TG 失败 {e!r}"[:200])


def dispatch_running():
    f = open(HERE / ".dispatch.lock", "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(f, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True


def main():
    now = time.time()
    wd = load(WD, {})
    problems = []
    try:
        age = now - HB.stat().st_mtime
    except FileNotFoundError:
        age = None
    if age is not None and age > STALE:
        problems.append(f"轮询心跳 {int(age // 60)} 分钟没更新")
    st = load(STATE, {})
    if st.get("limit_until", 0) <= now and not dispatch_running():
        for i in load(PENDING, []):
            if i.get("retry_at", 0) > now:
                continue
            try:
                t = time.mktime(time.strptime(i.get("time", ""), "%Y-%m-%d %H:%M"))
            except ValueError:
                continue
            waited = now - max(t, i.get("retry_at", 0))
            if waited > STUCK:
                problems.append(f"消息 {i.get('msg_id')} 排队 {int(waited // 60)} 分钟没处理")
                break
    if problems:
        why = "；".join(problems)
        log(f"异常：{why}，重启 {CFG.SERVICE_LABEL}")
        r = subprocess.run(["/bin/launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{CFG.SERVICE_LABEL}"],
                           capture_output=True, text=True, timeout=30)
        if now - wd.get("alerted", 0) > COOLDOWN:
            tg(f"🐶 看门狗：{why}，已自动重启轮询进程（rc={r.returncode}）。")
            wd["alerted"] = now
        wd["bad"] = True
    elif wd.get("bad"):
        log("已恢复")
        if wd.get("alerted"):
            tg("🐶 看门狗：轮询已恢复正常。")
        wd = {"alerted": wd.get("alerted", 0)}   # 冷却照算，防反复抖动刷屏
    WD.write_text(json.dumps(wd))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"出错 {e!r}"[:300])
