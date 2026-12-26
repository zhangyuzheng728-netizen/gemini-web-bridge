"""Offline contract tests for the MCP server and standalone CLI."""

from __future__ import annotations

import asyncio
import inspect
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from gemini_web_bridge import mcp_server
from gemini_web_bridge.models import (
    DispatchResult,
    HealthResult,
    STATUS_ERROR,
    STATUS_NEED_HUMAN_BROWSER,
    STATUS_OK,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_PATH = REPO_ROOT / "gemini_web_bridge" / "cli.py"

EXPECTED_HEALTH_KEYS = {"status", "cdp_url", "logged_in", "page_url", "error"}
EXPECTED_DISPATCH_KEYS = {
    "status",
    "mode",
    "text",
    "media_files",
    "error",
    "chat_url",
    "active_model",
    "timings_ms",
}


class FakeCDPClient:
    def __init__(
        self,
        health: Any = None,
        *,
        cdp_url: str = "http://127.0.0.1:9222",
    ) -> None:
        self.cdp_url = cdp_url
        self.selector_store = None
        self.health = health if health is not None else HealthResult(
            ok=True,
            status=STATUS_OK,
            cdp_url=cdp_url,
            page_url="https://gemini.google.com/app",
            logged_in=True,
            error=None,
        )
        self.closed = False
        self.check_calls = 0
        self.check_kwargs: list[dict[str, Any]] = []

    async def check_health(self, **kwargs: Any) -> Any:
        self.check_calls += 1
        self.check_kwargs.append(kwargs)
        if isinstance(self.health, Exception):
            raise self.health
        return self.health

    async def close(self) -> None:
        self.closed = True


class FakeDispatcher:
    def __init__(self, result: Any = None, *, error: Exception | None = None) -> None:
        self.result = result if result is not None else DispatchResult(
            status=STATUS_OK,
            mode="prompt",
            text="hello",
            media_files=[],
            error=None,
        )
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def dispatch(
        self,
        *,
        mode: str,
        prompt: str,
        timeout_sec: float = 180,
    ) -> Any:
        self.calls.append({"mode": mode, "prompt": prompt, "timeout_sec": timeout_sec})
        if self.error is not None:
            raise self.error
        return self.result


async def _resolve(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _list_tools(server: Any) -> list[Any]:
    return await _resolve(server.list_tools())


async def _call_tool(server: Any, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    result = await _resolve(server.call_tool(name, arguments))
    content = getattr(result, "content", result)
    if isinstance(content, (list, tuple)):
        for item in content:
            text = getattr(item, "text", None)
            if text is not None:
                return json.loads(text)
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                return json.loads(item["text"])
    if isinstance(content, str):
        return json.loads(content)
    if isinstance(content, dict):
        return content
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    raise AssertionError(f"Unable to extract JSON payload from tool result: {result!r}")


def test_mcp_server_registers_exactly_two_tools() -> None:
    server = mcp_server.create_server(
        client_factory=FakeCDPClient,
        dispatcher_factory=lambda _client: FakeDispatcher(),
    )
    tools = asyncio.run(_list_tools(server))
    names = [tool.name for tool in tools]
    assert names == ["gemini_web_health", "gemini_web_dispatch"]

    dispatch_tool = next(t for t in tools if t.name == "gemini_web_dispatch")
    schema = getattr(dispatch_tool, "input_schema", None) or getattr(
        dispatch_tool, "inputSchema", {}
    )
    properties = schema.get("properties", {})
    assert {"mode", "prompt", "timeout_sec", "new_chat", "chat_url", "model_preference"} <= set(properties)
    assert schema.get("required") == ["mode", "prompt"]
    assert properties["timeout_sec"].get("default") == 30
    assert properties["model_preference"].get("default") == "fast"


def test_mcp_health_tool_returns_exact_schema_and_closes_client() -> None:
    clients: list[FakeCDPClient] = []

    def factory() -> FakeCDPClient:
        client = FakeCDPClient()
        clients.append(client)
        return client

    server = mcp_server.create_server(client_factory=factory)
    payload = asyncio.run(_call_tool(server, "gemini_web_health", {}))

    assert set(payload) == EXPECTED_HEALTH_KEYS
    assert payload == {
        "status": "OK",
        "cdp_url": "http://127.0.0.1:9222",
        "logged_in": True,
        "page_url": "https://gemini.google.com/app",
        "error": None,
    }
    assert len(clients) == 1
    assert clients[0].check_calls == 1
    assert clients[0].closed is True


def test_mcp_health_tool_reports_need_human_without_leaking_extra_fields() -> None:
    health = HealthResult(
        ok=False,
        status=STATUS_NEED_HUMAN_BROWSER,
        cdp_url="http://127.0.0.1:9222",
        page_url="https://accounts.google.com/ServiceLogin",
        logged_in=False,
        needs_human=True,
        detail="Complete login manually.",
        error="Redirected to accounts.google.com",
    )
    server = mcp_server.create_server(client_factory=lambda: FakeCDPClient(health))
    payload = asyncio.run(_call_tool(server, "gemini_web_health", {}))

    assert set(payload) == EXPECTED_HEALTH_KEYS
    assert payload["status"] == STATUS_NEED_HUMAN_BROWSER
    assert payload["logged_in"] is False
    assert payload["error"] == "Redirected to accounts.google.com"


def test_mcp_dispatch_tool_returns_exact_schema_and_passes_arguments() -> None:
    dispatcher = FakeDispatcher(
        DispatchResult(
            status=STATUS_OK,
            mode="image",
            text="Generated image",
            media_files=[r"X:\mock_outputs\20260101_120000_000000\media_01.png"],
            error=None,
        )
    )
    server = mcp_server.create_server(
        client_factory=FakeCDPClient,
        dispatcher_factory=lambda _client: dispatcher,
    )
    payload = asyncio.run(
        _call_tool(
            server,
            "gemini_web_dispatch",
            {"mode": "image", "prompt": "a red fox", "timeout_sec": 45},
        )
    )

    assert set(payload) == EXPECTED_DISPATCH_KEYS
    assert payload == {
        "status": "OK",
        "mode": "image",
        "text": "Generated image",
        "media_files": [r"X:\mock_outputs\20260101_120000_000000\media_01.png"],
        "error": None,
        "chat_url": "",
        "active_model": "",
        "timings_ms": {},
    }
    assert dispatcher.calls == [
        {"mode": "image", "prompt": "a red fox", "timeout_sec": 45}
    ]


def test_mcp_dispatch_tool_default_timeout_is_30() -> None:
    dispatcher = FakeDispatcher()
    server = mcp_server.create_server(
        client_factory=FakeCDPClient,
        dispatcher_factory=lambda _client: dispatcher,
    )
    payload = asyncio.run(
        _call_tool(
            server,
            "gemini_web_dispatch",
            {"mode": "prompt", "prompt": "hello"},
        )
    )
    assert set(payload) == EXPECTED_DISPATCH_KEYS
    assert dispatcher.calls[0]["timeout_sec"] == 30


def test_mcp_dispatch_tool_maps_exceptions_to_structured_error() -> None:
    dispatcher = FakeDispatcher(error=RuntimeError("boom"))
    server = mcp_server.create_server(
        client_factory=FakeCDPClient,
        dispatcher_factory=lambda _client: dispatcher,
    )
    payload = asyncio.run(
        _call_tool(
            server,
            "gemini_web_dispatch",
            {"mode": "video", "prompt": "animate", "timeout_sec": 10},
        )
    )
    assert set(payload) == EXPECTED_DISPATCH_KEYS
    assert payload["status"] == STATUS_ERROR
    assert payload["mode"] == "video"
    assert payload["text"] == ""
    assert payload["media_files"] == []
    assert "RuntimeError: boom" in (payload["error"] or "")


def test_mcp_health_tool_maps_exceptions_to_need_human() -> None:
    clients: list[FakeCDPClient] = []

    def factory() -> FakeCDPClient:
        client = FakeCDPClient(RuntimeError("cdp down"))
        clients.append(client)
        return client

    server = mcp_server.create_server(client_factory=factory)
    payload = asyncio.run(_call_tool(server, "gemini_web_health", {}))
    assert set(payload) == EXPECTED_HEALTH_KEYS
    assert payload["status"] == STATUS_NEED_HUMAN_BROWSER
    assert payload["logged_in"] is False
    assert "RuntimeError: cdp down" in (payload["error"] or "")
    assert clients[0].closed is True


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CLI_PATH), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )


def test_cli_help_exits_zero_and_lists_contract_flags() -> None:
    proc = _run_cli("--help")
    assert proc.returncode == 0, proc.stderr
    stdout = proc.stdout
    for flag in (
        "--mode",
        "--prompt",
        "--timeout-sec",
        "--health",
        "--dry-run",
        "--cdp-url",
        "--selectors",
        "--outputs-dir",
    ):
        assert flag in stdout


def test_cli_dry_run_image_returns_valid_json() -> None:
    proc = _run_cli("--dry-run", "--mode", "image", "--prompt", "test")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert set(payload) == EXPECTED_DISPATCH_KEYS
    assert payload["status"] == "DRY_RUN"
    assert payload["mode"] == "image"
    assert payload["text"] == "test"
    assert payload["media_files"] == []
    assert payload["error"] == ""


@pytest.mark.parametrize(
    "args",
    [
        ("--dry-run", "--mode", "audio", "--prompt", "test"),
        ("--dry-run", "--mode", "image", "--prompt", "   "),
        ("--dry-run", "--mode", "image", "--prompt", "test", "--timeout-sec", "0"),
        (
            "--dry-run",
            "--mode",
            "image",
            "--prompt",
            "test",
            "--cdp-url",
            "http://example.com:9222",
        ),
    ],
)
def test_cli_dry_run_invalid_arguments_fail_cleanly(args: tuple[str, ...]) -> None:
    proc = _run_cli(*args)
    assert proc.returncode != 0
    assert proc.stderr.strip() != ""


def test_cli_does_not_eagerly_import_mcp() -> None:
    source = CLI_PATH.read_text(encoding="utf-8")
    assert "from mcp" not in source
    assert "import mcp" not in source
