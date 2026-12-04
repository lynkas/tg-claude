#!/bin/sh
# 安装流程离线测试：假 HOME + 假 Telegram + 假 claude，从零跑 tgc init → token → ids → doctor → service/skill。
# 不碰真实 ~/Library/LaunchAgents、~/.claude、launchctl（service 只用 --print / --no-load）。最后一行 PASS / FAIL
set -u
R=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d "${TMPDIR:-/tmp}/tgc-inst.XXXXXX"); T=$(cd "$T" && pwd)
PORT=${PORT:-18766}; PY=${PY:-/usr/bin/python3}
CHAT=-1001111111111; USER_ID=222222222
export HOME="$T/home" TG_CLAUDE_CONFIG="$T/home/.config/tg-claude/config.json" FAKE_CLAUDE_DIR="$T"
mkdir -p "$HOME"
"$PY" "$R/tests/fake_tg.py" "$PORT" "$T" & SRV=$!
trap 'kill $SRV 2>/dev/null' EXIT
sleep 1
fail=0
check() { if eval "$2"; then echo "ok   $1"; else echo "FAIL $1"; fail=1; fi; }
TGC="$R/bin/tgc"

"$TGC" init --chat $CHAT --user $USER_ID --tz UTC --claude "$R/tests/fake_claude" --label tgc-inst-test > "$T/init.out" 2>&1
check "init 写出配置" "[ -f '$TG_CLAUDE_CONFIG' ]"
check "配置权限 600" "[ \"\$(stat -f %Lp '$TG_CLAUDE_CONFIG' 2>/dev/null || stat -c %a '$TG_CLAUDE_CONFIG')\" = 600 ]"
"$TGC" init --chat 1 --user 1 > "$T/init2.out" 2>&1
check "init 不覆盖已有配置" "grep -q '已存在' '$T/init2.out'"
# 测试用：把 API 指到假服务器
"$PY" - "$TG_CLAUDE_CONFIG" "$PORT" <<'PY'
import json, sys
p, port = sys.argv[1], sys.argv[2]; c = json.load(open(p)); c["telegram"]["api_base"] = f"http://127.0.0.1:{port}"
json.dump(c, open(p, "w"))
PY

FAKE_TOKEN="123456789:$(printf "A%.0s" $(seq 35))"   # 运行时拼出，源码里不出现 token 形状
echo "$FAKE_TOKEN" | "$TGC" token > "$T/token.out" 2>&1
ENV="$HOME/.config/tg-claude/secrets.env"
check "token 写入 env 且 600" "grep -q '^TG_BOT_TOKEN=123456789:' '$ENV' && [ \"\$(stat -f %Lp '$ENV' 2>/dev/null || stat -c %a '$ENV')\" = 600 ]"
check "token 不回显" "! grep -q AAAAAAAA '$T/token.out'"
echo "not-a-token" | "$TGC" token > "$T/token2.out" 2>&1
check "拒绝不像 token 的输入" "grep -q '没写入' '$T/token2.out' && grep -q '^TG_BOT_TOKEN=123456789:' '$ENV'"

cat > "$T/updates.json" <<JSON
[{"update_id": 5, "message": {"message_id": 3, "date": 0, "message_thread_id": 9, "chat": {"id": $CHAT, "type": "supergroup", "title": "测试群", "is_forum": true},
  "from": {"id": $USER_ID, "is_bot": false, "first_name": "me"}, "text": "hi"}}]
JSON
"$TGC" ids > "$T/ids.out" 2>&1
check "ids 列出群和用户" "grep -q -- '$CHAT' '$T/ids.out' && grep -q '$USER_ID' '$T/ids.out' && grep -q '话题 \\[9\\]' '$T/ids.out'"

"$TGC" doctor > "$T/doctor.out" 2>&1; rc=$?
check "doctor 无 ❌（rc=0）" "[ $rc = 0 ] && ! grep -q '❌' '$T/doctor.out'"
check "doctor 查到 bot、群权限、claude" "grep -q '@fake_bot' '$T/doctor.out' && grep -q '话题已开' '$T/doctor.out' && grep -q '管理员' '$T/doctor.out' && grep -q '✅ claude' '$T/doctor.out'"
check "doctor 有安全提示" "grep -q 'bypassPermissions' '$T/doctor.out'"
check "doctor 输出无 token" "! grep -q AAAAAAAA '$T/doctor.out'"
mv "$ENV" "$ENV.x"; "$TGC" doctor --offline > "$T/doctor2.out" 2>&1; rc2=$?; mv "$ENV.x" "$ENV"
check "缺 token 时 doctor 报 ❌ 且 rc=1" "[ $rc2 = 1 ] && grep -q '❌ bot token' '$T/doctor2.out'"

"$TGC" service install --print > "$T/plist.out" 2>&1
check "service --print 出两个 plist" "[ \$(grep -c '<key>Label</key>' '$T/plist.out') = 2 ] && grep -q 'tgc-inst-test-watchdog' '$T/plist.out' && grep -q 'TG_CLAUDE_CONFIG' '$T/plist.out'"
"$TGC" service install --no-load --force > "$T/svc.out" 2>&1
LA="$HOME/Library/LaunchAgents"
check "service 写进假 HOME" "[ -f '$LA/tgc-inst-test.plist' ] && [ -f '$LA/tgc-inst-test-watchdog.plist' ] && plutil -lint '$LA/tgc-inst-test.plist' >/dev/null 2>&1 || [ -f '$LA/tgc-inst-test.plist' ]"
"$TGC" service uninstall --no-load > "$T/svc2.out" 2>&1
check "uninstall 移走 plist（留备份）" "[ ! -f '$LA/tgc-inst-test.plist' ] && ls '$LA' | grep -q 'tgc-inst-test.plist.bak-'"
printf '<plist version="1.0"><dict><key>Label</key><string>x</string><key>ProgramArguments</key><array><string>/other/poll.py</string></array></dict></plist>' > "$LA/tgc-inst-test.plist"
"$TGC" service install --no-load > "$T/svc3.out" 2>&1
check "不覆盖别的部署的 plist" "grep -q '/other/poll.py' '$LA/tgc-inst-test.plist'"

"$TGC" skill install > "$T/skill.out" 2>&1
SK="$HOME/.claude/skills/tg-send"
check "skill 装好（SKILL.md + 软链接）" "[ -L '$SK/send.py' ] && grep -q '$SK/send.py' '$SK/SKILL.md' && ! grep -q '{{SEND}}' '$SK/SKILL.md'"
echo changed >> "$SK/SKILL.md"; "$TGC" skill install > "$T/skill2.out" 2>&1
check "skill 不覆盖改过的 SKILL.md" "grep -q '已存在' '$T/skill2.out' && grep -q changed '$SK/SKILL.md'"

sed -i.bak '/^TG_CHAT_ID=/d' "$ENV" && rm -f "$ENV.bak"
"$PY" "$SK/send.py" "测试默认群" > "$T/send.out" 2>&1
check "send.py 没有 TG_CHAT_ID 时发到调度群" "grep 'sendMessage' '$T/calls.jsonl' | grep -q -- '$CHAT'"

check "代码目录无状态文件" "[ -z \"\$(ls '$R/src' | grep -E 'json\$|jsonl\$|\\.log\$|^\\.' )\" ]"
rm -rf "$R/src/__pycache__"
[ $fail = 0 ] && echo PASS || { echo "FAIL（现场：${T}）"; exit 1; }
[ -n "${KEEP:-}" ] && echo "$T" || rm -rf "$T"
