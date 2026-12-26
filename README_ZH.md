# gemini-web-bridge（中文文档）

[English](./README.md) | [MIT License](./LICENSE)

基于本地 Chrome CDP（`127.0.0.1:9222`）的 Gemini 网页版 stdio MCP 与 CLI 桥接器，内置常驻保活会话、思考冻死自动恢复、跨进程单飞锁与限流冷却熔断机制。

> **重点免责与合规声明**
> 1. **非官方独立社区项目**：本项目为独立开源工具，与 Google / Google Gemini **无任何隶属、授权、合作或背书关系**。
> 2. **仅限个人合法本地使用**：本工具仅限个人学习、技术研究及使用**本人合法已登录账号**进行本地辅助工作流。**严禁**用于批量抓取、绕过风控/限流/人机验证、商业分发或任何违反平台服务条款及当地法律法规的用途。
> 3. **自动化风险自担**：网页自动化高度依赖前端 DOM 结构，可能随页面更新失效，或触发限流、验证码、临时冷却乃至账号受限；**所有风险与后果均由使用者自行承担**。
> 4. **MIT“现状”授权**：本软件按 [MIT 协议](./LICENSE)以“现状（AS IS）”提供，不作任何明示或默示担保。

## 架构与韧性机制

- **独立 Chrome Profile（`start_chrome_debug.ps1`）**：以 `--remote-debugging-port=9222 --remote-debugging-address=127.0.0.1` 启动独立 `./chrome_profile` 目录，**硬性拒绝**复用日常 Chrome / Edge / Chromium 的默认 `User Data` 目录。
- **常驻保活与假连接重建（`gemini_web_bridge/mcp_server.py`）**：维护温热 Playwright CDP 连接（`connect_timeout_ms=2000`、`connect_retries=1`、`fast_probe_timeout_sec=0.5`）；每次调用前做 `1.0s` `page.evaluate("1")` 探活，管道假死自动重建并重试 1 次。
- **冻死恢复与熔断（`gemini_web_bridge/dispatcher.py`）**：
  - 跨进程锁（`.bridge.lock` + `.bridge.lock.meta`，超时 `300.0s`，僵尸锁 TTL `360.0s`）按 PID 存活自愈。
  - 思考卡死检测：基础 `28.0s`，`prompt` 且 `timeout_sec<=45` 时收紧为 `12.0s`；触发后点 Stop、静置 `2.5s`、刷新回 `/app`、降级 `fast` 重试 `1` 次。
  - 跨进程熔断器（`.bridge.circuit.json`）：连续 `2` 次冻死/超时后自动冷却 `30.0s`（可通过环境变量 `GEMINI_WEB_COOLDOWN_SEC` 覆盖），返回 `status="RATE_LIMITED"` / `error_code="WEB_COOLDOWN_ACTIVE"`。
- **安全边界**：CDP 地址严格限制为 `http://127.0.0.1:<port>` 或 `http://localhost:<port>`（防 SSRF）；健康检查绝不返回 Cookie 或账号凭证。

## MCP 工具（2 个）

| 工具名 | 用途 |
| --- | --- |
| `gemini_web_health()` | 只读检查本地 CDP 连通性与 Gemini 登录/验证状态 |
| `gemini_web_dispatch(mode, prompt, timeout_sec=30, new_chat=True, chat_url=None, model_preference="fast", model_priority=None)` | 发送 `prompt` / `image` / `video` 任务并返回结构化文本或本地媒体路径 |

## 快速开始

1. **创建虚拟环境并安装依赖**（直连本地 Chrome CDP，无需下载浏览器二进制）：
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
2. **启动独立调试 Chrome 并手动登录一次 Gemini**：
   ```powershell
   .\start_chrome_debug.ps1 -DryRun
   .\start_chrome_debug.ps1
   ```
   （可选的开机静默拉起脚本位于 [`scripts/`](./scripts/)：`launch_chrome_debug_silent.ps1` 与 `install_chrome_autostart.ps1`。）
3. **只读验活与干跑测试**：
   ```powershell
   .\.venv\Scripts\python.exe gemini_web_bridge\cli.py --health
   .\.venv\Scripts\python.exe gemini_web_bridge\cli.py --mode prompt --prompt "hello" --dry-run
   ```
4. **注册 MCP**：将 [`mcp_config.example.json`](./mcp_config.example.json) 合并至你的 MCP 客户端配置（替换 `<REPO_ROOT>`，并保持 `env.PYTHONPATH` 指向仓库根目录，避免本地 `selectors.py` 遮蔽标准库）。
5. **运行离线单测与检查**：
   ```powershell
   .\.venv\Scripts\python.exe -m pytest -q
   .\.venv\Scripts\python.exe -m ruff check --select F,SIM .
   ```

## 开源协议

基于 [MIT License](./LICENSE) 开源。
