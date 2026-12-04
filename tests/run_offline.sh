#!/bin/sh
# 离线端到端：假 Telegram + 假 claude + 临时状态目录。不碰真实群、真实 claude 会话和 ~/.claude.json。
# 用法：tests/run_offline.sh   → 最后一行 PASS / FAIL
set -u
R=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d "${TMPDIR:-/tmp}/tgc-test.XXXXXX")
T=$(cd "$T" && pwd)
PORT=${PORT:-18765}
PY=${PY:-/usr/bin/python3}
CHAT=-1001111111111; USER_ID=222222222
mkdir -p "$T/state" "$T/home"
cat > "$T/config.json" <<JSON
{"general": {"timezone": "UTC", "state_dir": "$T/state", "default_cwd": "$T/work", "trust_roots": [], "service_label": "tgc-test"},
 "telegram": {"env_file": "$T/secrets.env", "dispatch_chats": [$CHAT], "allowed_users": [$USER_ID], "api_base": "http://127.0.0.1:$PORT"},
 "claude": {"bin": "$R/tests/fake_claude", "launch_via": "direct", "projects_dir": "$T/projects"},
 "prompt": {"local_file": "$T/none.md"}}
JSON
printf 'TG_BOT_TOKEN=000:fake\nTG_CHAT_ID=%s\n' "$CHAT" > "$T/secrets.env"
export TG_CLAUDE_CONFIG="$T/config.json" FAKE_CLAUDE_DIR="$T" TG_ENV_FILE="$T/secrets.env"
"$PY" "$R/tests/fake_tg.py" "$PORT" "$T" & SRV=$!
trap 'kill $SRV 2>/dev/null' EXIT
sleep 1
fail=0
check() { if eval "$2"; then echo "ok   $1"; else echo "FAIL $1"; fail=1; fi; }

# 1) send.py 发到假服务器
"$PY" "$R/src/send.py" "会话：test
你好 \`code\`
---
**任务**
测试
**结论**
通过" > "$T/send.out" 2>&1
check "send.py 发出消息" "grep -q '\"sendMessage\"' '$T/calls.jsonl'"

# 2) poll.py 收一条合格消息 → 入队 → 调度（假 claude -p）
cat > "$T/updates.json" <<JSON
[{"update_id": 1, "message": {"message_id": 7, "date": 1700000000, "chat": {"id": $CHAT, "type": "supergroup", "title": "t"},
  "from": {"id": $USER_ID, "is_bot": false, "first_name": "u"}, "text": "帮我查一下负载"}},
 {"update_id": 2, "message": {"message_id": 8, "date": 1700000000, "chat": {"id": $CHAT, "type": "supergroup", "title": "t"},
  "from": {"id": 999, "is_bot": false, "first_name": "x"}, "text": "陌生人"}}]
JSON
"$PY" "$R/src/poll.py" --once
for i in $(seq 1 30); do grep -qE -- '(^| )-p ' "$T/claude-calls.log" 2>/dev/null && [ "$("$PY" -c "import json;print(len(json.load(open('$T/state/pending.json'))))" 2>/dev/null)" = 0 ] && break; sleep 1; done
check "调度调用了 claude -p" "grep -qE -- '(^| )-p ' '$T/claude-calls.log'"
check "调度用了渲染后的规则" "grep -q 'listener-prompt.rendered.md' '$T/claude-calls.log' && grep -q '$T/state/routes.jsonl' '$T/state/listener-prompt.rendered.md'"
check "只送了用户本人的消息" "grep -q '帮我查一下负载' '$T/claude-stdin.txt' && ! grep -q '陌生人' '$T/claude-stdin.txt'"
check "队列清空" "[ \"\$($PY -c \"import json;print(len(json.load(open('$T/state/pending.json'))))\")\" = 0 ]"
check "offset 已前进" "grep -q '\"offset\": 3' '$T/state/state.json'"

# 3) 看板刷新（假 claude agents 返回空）
"$PY" "$R/src/board.py" refresh >/dev/null 2>&1
check "看板发到假服务器" "grep -q 'createForumTopic\\|editMessageText\\|sendMessage' '$T/calls.jsonl'"

# 4) 状态都在临时目录，代码目录里没有生成状态文件
check "代码目录无状态文件" "[ -z \"\$(ls '$R/src' | grep -E 'json\$|jsonl\$|\\.log\$|^\\.' )\" ]"
check "日志里没有 token" "! grep -rq '000:fake' '$T/state'"

[ $fail = 0 ] && echo PASS || { echo "FAIL（现场：${T}）"; exit 1; }
[ -n "${KEEP:-}" ] && echo "$T" || rm -rf "$T"
