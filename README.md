# gemini-web-bridge

[中文文档](./README_ZH.md) | [MIT License](./LICENSE)

Local Chrome CDP (`127.0.0.1:9222`) stdio MCP server and CLI bridge for Gemini Web, featuring a persistent keepalive session, stalled-thinking recovery, cross-process locking, and a rate-limit cooldown circuit breaker.

> **Important Disclaimer & Acceptable Use**
> 1. **Unofficial Community Project**: `gemini-web-bridge` is an independent open-source project and is **not** affiliated with, authorized, sponsored, or endorsed by Google or Google Gemini.
> 2. **Personal Local Workflow Only**: Intended strictly for personal learning, research, and local assistive workflows using your own legally authenticated account. **Do not** use for bulk scraping, bypassing rate limits or bot protections, commercial redistribution, or anything violating platform Terms of Service or applicable laws.
> 3. **Risk & Stability Notice**: Web UI automation may break when upstream pages change, or trigger rate limits, CAPTCHAs, or account restrictions. Users assume all risks and responsibilities.
> 4. **MIT AS-IS**: Provided **"AS IS"** without warranty of any kind under the [MIT License](./LICENSE).

## Architecture & Resilience

- **Isolated Chrome Profile (`start_chrome_debug.ps1`)**: Launches Chrome with `--remote-debugging-port=9222 --remote-debugging-address=127.0.0.1` using a dedicated `./chrome_profile` directory. Explicitly **refuses** daily Chrome / Edge / Chromium `User Data` profiles.
- **Keepalive Session (`gemini_web_bridge/mcp_server.py`)**: Maintains a warm Playwright CDP connection (`connect_timeout_ms=2000`, `connect_retries=1`, `fast_probe_timeout_sec=0.5`) with a `1.0s` `page.evaluate("1")` liveness probe that auto-recreates dead pipes and retries once.
- **Stall Recovery & Circuit Breaker (`gemini_web_bridge/dispatcher.py`)**:
  - Cross-process lock (`.bridge.lock` + `.bridge.lock.meta`, wait timeout `300.0s`, stale TTL `360.0s`) with PID liveness self-healing.
  - Frozen-thinking timeout: base `28.0s`, tightened to `12.0s` for `prompt` requests with `timeout_sec<=45`; clicks Stop, rests `2.5s`, reloads `/app`, downgrades to `fast`, and retries once.
  - Cross-process JSON circuit breaker (`.bridge.circuit.json`): opens after `2` consecutive freezes/timeouts for `30.0s` (override via `GEMINI_WEB_COOLDOWN_SEC`), returning `status="RATE_LIMITED"` / `error_code="WEB_COOLDOWN_ACTIVE"`.
- **Security Boundaries**: SSRF guard restricts CDP endpoints strictly to `http://127.0.0.1:<port>` or `http://localhost:<port>`. Health checks never expose cookies or credentials.

## MCP Tools (2)

| Tool | Purpose |
| --- | --- |
| `gemini_web_health()` | Read-only check of local CDP connectivity and Gemini login/verification state |
| `gemini_web_dispatch(mode, prompt, timeout_sec=30, new_chat=True, chat_url=None, model_preference="fast", model_priority=None)` | Dispatch `prompt`, `image`, or `video` requests and return structured text / local media paths |

## Quick Start

1. **Create venv and install dependencies** (connects via CDP to your local Chrome — no Chromium binary download required):
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
2. **Start isolated debug Chrome & sign in manually once**:
   ```powershell
   .\start_chrome_debug.ps1 -DryRun
   .\start_chrome_debug.ps1
   ```
   (Optional silent logon autostart helpers live under [`scripts/`](./scripts/): `launch_chrome_debug_silent.ps1` and `install_chrome_autostart.ps1`.)
3. **Check health & run a dry-run dispatch**:
   ```powershell
   .\.venv\Scripts\python.exe gemini_web_bridge\cli.py --health
   .\.venv\Scripts\python.exe gemini_web_bridge\cli.py --mode prompt --prompt "hello" --dry-run
   ```
4. **Register MCP**: Merge [`mcp_config.example.json`](./mcp_config.example.json) into your MCP client configuration (replace `<REPO_ROOT>` and keep `env.PYTHONPATH` pointing at the repo root).
5. **Run offline tests & lint**:
   ```powershell
   .\.venv\Scripts\python.exe -m pytest -q
   .\.venv\Scripts\python.exe -m ruff check --select F,SIM .
   ```

## License

Released under the [MIT License](./LICENSE).
