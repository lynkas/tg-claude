#!/usr/bin/env python3
"""把目录标记为 Claude Code 已信任（等同在该目录交互式接受信任提示），供 tg 调度会话开 `claude --bg` 用。
只允许 ~ 下的子目录和配置 trust_roots 下的目录；~ 本身不行（Claude 规定家目录只能逐会话信任）。
用法：trust.py <目录>..."""
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tgconf as TC
CFG = Path("~/.claude.json").expanduser()
HOME = Path.home()
dirs = []
for a in sys.argv[1:]:
    p = Path(a).expanduser().resolve()
    if not p.is_dir():
        sys.exit(f"不是目录：{p}")
    if p == HOME or not (p.is_relative_to(HOME) or any(p.is_relative_to(r) for r in TC.TRUST_ROOTS)):
        sys.exit(f"不允许：{p}（只限 ~ 下子目录和 trust_roots 下）")
    dirs.append(str(p))
if not dirs:
    sys.exit(__doc__)
d = json.loads(CFG.read_text())
for p in dirs:
    d.setdefault("projects", {}).setdefault(p, {})["hasTrustDialogAccepted"] = True
tmp = CFG.with_name(f".claude.json.tg-trust-{os.getpid()}")
tmp.write_text(json.dumps(d, indent=2, ensure_ascii=False))
os.replace(tmp, CFG)
print("已信任：", *dirs)
