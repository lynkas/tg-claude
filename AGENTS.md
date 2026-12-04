# 给 AI 助手

- **用户要你安装 tg-claude**：照 `INSTALL.md` 做。标 🛑 的步骤只能由用户本人完成；用户没明确同意安全风险前不要装；token 不打印、不复述、不提交。
- **改代码**：只用 Python 标准库，要兼容 3.9（macOS 自带的 `/usr/bin/python3`）。所有个人信息（群 id、用户 id、路径、token）只能放在配置文件里，不进仓库。提交前跑：
  ```sh
  tests/run_offline.sh && tests/run_install.sh && tests/privacy_scan.sh
  ```
  三个都要输出 PASS / privacy ok。
- 代码结构和对 Claude Code 内部细节的依赖见 `README.md`。
