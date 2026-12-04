#!/bin/sh
# 提交前扫描：仓库里不能有 bot token、真实群/用户 id、个人路径、邮箱。命中即失败。
cd "$(dirname "$0")/.." || exit 1
files=$(git ls-files 2>/dev/null; git ls-files --others --exclude-standard 2>/dev/null)
hits=$(echo "$files" | grep -v '^tests/privacy_scan.sh$' | xargs grep -nE \
  '[0-9]{8,10}:[A-Za-z0-9_-]{30,}|-100[0-9]{10}|/Users/[a-z]|/home/[a-z]|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[a-z]{2,}' 2>/dev/null \
  | grep -vE -- '-1001234567890|-1001111111111|user@localhost|noreply@')
if [ -n "$hits" ]; then echo "$hits" | cut -c1-160; echo "PRIVACY FAIL"; exit 1; fi
echo "privacy ok"
