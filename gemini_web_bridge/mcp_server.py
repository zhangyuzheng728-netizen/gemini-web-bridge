"""Official MCP stdio server exposing the Gemini Web Bridge tools."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import inspect
import logging
import re
import sys
from pathlib import Path
from typing import Any, Callable, Optional

if __package__ in (None, ""):
    # Direct script execution puts this directory first on sys.path; our
    # selectors.py would shadow the stdlib ``selectors`` module imported by
    # uvicorn/mcp. Route imports through the parent package instead.
    _script_dir = Path(__file__).resolve().parent
    _parent_dir = _script_dir.parent
    _cleaned_path: list[str] = []
    for _entry in sys.path:
        try:
            _resolved_entry = Path(_entry or ".").resolve()
        except OSError:
            _cleaned_path.append(_entry)
            continue
        if _resolved_entry != _script_dir:
            _cleaned_path.append(_entry)
    if str(_parent_dir) not in _cleaned_path:
        _cleaned_path.insert(0, str(_parent_dir))
    sys.path[:] = _cleaned_path

    from gemini_web_bridge.cdp_client import GeminiCDPClient
    from gemini_web_bridge.dispatcher import GeminiDispatcher
    from gemini_web_bridge.models import (
        DEFAULT_CDP_URL,
        DispatchResult,
        STATUS_ERROR,
        STATUS_NEED_HUMAN_BROWSER,
    )
else:
    from .cdp_client import GeminiCDPClient
    from .dispatcher import GeminiDispatcher
    from .models import (
        DEFAULT_CDP_URL,
        DispatchResult,
        STATUS_ERROR,
        STATUS_NEED_HUMAN_BROWSER,
    )

# The official Python SDK renamed FastMCP to MCPServer in mcp 2.x.
try:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _MCPServer
except Exception:  # pragma: no cover - exercised with the installed mcp 2.x SDK
    try:  # mcp 2.x
        from mcp.server.mcpserver import MCPServer as _MCPServer
    except Exception:  # pragma: no cover - only if mcp is not installed
        _MCPServer = None  # type: ignore[assignment,misc]


LOGGER = logging.getLogger("gemini_web_bridge.mcp_server")
SERVER_NAME = "gemini-web-bridge"
DEFAULT_DISPATCH_TIMEOUT_SEC = 30
DEFAULT_MODEL_PREFERENCE = "fast"
_TRANSPORT_ERROR_RE = re.compile(
    r"target\s+closed|connection\s+closed|has\s+been\s+closed|websocket|"
    r"cdp\s+port|execution\s+context\s+was\s+destroyed|playwright|"
    r"browser\s+has\s+been\s+closed",
    re.IGNORECASE,
)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _enum_or_str(value: Any) -> str:
    enum_value = getattr(value, "value", None)
    return str(enum_value if enum_value is not None else value)


def _health_result_to_dict(health: Any, fallback_cdp_url: str = DEFAULT_CDP_URL) -> dict[str, Any]:
    """Project a HealthResult (or dict) to the exact public five-key schema."""
    if isinstance(health, dict):
        raw_status = health.get("status", STATUS_NEED_HUMAN_BROWSER)
        return {
            "status": _enum_or_str(raw_status),
            "cdp_url": str(health.get("cdp_url") or fallback_cdp_url),
            "logged_in": bool(health.get("logged_in", False)),
            "page_url": str(health.get("page_url") or ""),
            "error": health.get("error"),
        }
    raw_status = getattr(health, "status", STATUS_NEED_HUMAN_BROWSER)
    raw_error = getattr(health, "error", None)
    return {
        "status": _enum_or_str(raw_status),
        "cdp_url": str(getattr(health, "cdp_url", None) or fallback_cdp_url),
        "logged_in": bool(getattr(health, "logged_in", False)),
        "page_url": str(getattr(health, "page_url", "") or ""),
        "error": None if raw_error is None else str(raw_error),
    }


def _dispatch_result_to_dict(result: Any, fallback_mode: str = "") -> dict[str, Any]:
    """Project a DispatchResult (or dict) to the public dispatch schema."""
    if isinstance(result, DispatchResult):
        data = result.to_dict()
    elif isinstance(result, dict):
        data = result
    elif hasattr(result, "to_dict"):
        data = result.to_dict()
    else:
        raise TypeError(f"Unsupported dispatch result type: {type(result).__name__}")

    status = data.get("status", STATUS_ERROR)
    mode = data.get("mode", fallback_mode)
    media_files = data.get("media_files") or []
    error = data.get("error")
    return {
        "status": _enum_or_str(status),
        "mode": _enum_or_str(mode),
        "text": str(data.get("text") or ""),
        "media_files": [str(item) for item in media_files],
        "error": None if error is None else str(error),
        "chat_url": str(data.get("chat_url") or ""),
        "active_model": str(data.get("active_model") or ""),
        "timings_ms": dict(data.get("timings_ms") or {}),
    }


async def _close_client(client: Any) -> None:
    close = getattr(client, "close", None)
    if callable(close):
        try:
            await _maybe_await(close())
        except Exception:
            LOGGER.debug("Ignoring client close failure", exc_info=True)


class _PersistentBridgeSession:
    """Keeps a warm Playwright CDP connection and tab alive across MCP tool calls."""

    def __init__(self) -> None:
        self._client: Optional[GeminiCDPClient] = None
        self._dispatcher: Optional[GeminiDispatcher] = None
        self._lock = asyncio.Lock()

    def _is_alive(self) -> bool:
        if self._client is None or not getattr(self._client, "is_connected", False):
            return False
        page = getattr(self._client, "page", None)
        if page is not None:
            is_closed_fn = getattr(page, "is_closed", None)
            if callable(is_closed_fn):
                try:
                    if is_closed_fn():
                        return False
                except Exception:
                    return False
        return True

    def _create_fresh(self) -> tuple[GeminiCDPClient, GeminiDispatcher]:
        client = GeminiCDPClient(
            connect_timeout_ms=2000,
            connect_retries=1,
            fast_probe_timeout_sec=0.5,
        )
        dispatcher = GeminiDispatcher(
            client,
            selector_store=client.selector_store,
            poll_interval_sec=0.2,
            lock_caller="mcp_server",
        )
        self._client = client
        self._dispatcher = dispatcher
        return client, dispatcher

    async def _reset_unlocked(self) -> None:
        client = self._client
        self._client = None
        self._dispatcher = None
        if client is not None:
            await _close_client(client)

    def get(self) -> tuple[GeminiCDPClient, GeminiDispatcher]:
        if not self._is_alive():
            return self._create_fresh()
        assert self._client is not None and self._dispatcher is not None
        return self._client, self._dispatcher

    async def ensure_ready(self) -> tuple[GeminiCDPClient, GeminiDispatcher]:
        """Return a live client/dispatcher pair, probing active CDP pipe and closing dead drivers."""
        async with self._lock:
            alive = self._is_alive()
            if alive and self._client is not None:
                page = getattr(self._client, "page", None)
                eval_fn = getattr(page, "evaluate", None) if page is not None else None
                if callable(eval_fn):
                    try:
                        await asyncio.wait_for(_maybe_await(eval_fn("1")), timeout=1.0)
                    except Exception as exc:
                        LOGGER.warning(
                            "Persistent CDP liveness ping failed (%s: %s); recreating client",
                            type(exc).__name__,
                            exc,
                        )
                        alive = False
            if not alive:
                await self._reset_unlocked()
                return self._create_fresh()
            assert self._client is not None and self._dispatcher is not None
            return self._client, self._dispatcher

    async def reset(self) -> None:
        async with self._lock:
            await self._reset_unlocked()


def _is_transport_failure(status: str, error: Optional[str], client: Any, session: _PersistentBridgeSession) -> bool:
    if status not in (STATUS_ERROR, STATUS_NEED_HUMAN_BROWSER):
        return False
    if not getattr(client, "is_connected", True) or not session._is_alive():
        return True
    return bool(error and _TRANSPORT_ERROR_RE.search(str(error)))


async def run_health_check(
    client_factory: Optional[Callable[[], Any]] = None,
    *,
    session: Optional[_PersistentBridgeSession] = None,
) -> dict[str, Any]:
    """Run a read-only health check using injected factory or persistent warm session."""
    if client_factory is not None or session is None:
        factory = client_factory or (lambda: GeminiCDPClient())
        client: Any = None
        fallback_cdp_url = DEFAULT_CDP_URL
        try:
            client = factory()
            fallback_cdp_url = str(getattr(client, "cdp_url", None) or DEFAULT_CDP_URL)
            health = await _maybe_await(client.check_health())
            return _health_result_to_dict(health, fallback_cdp_url)
        except Exception as exc:
            LOGGER.warning("gemini_web_health failed: %s", exc)
            return {
                "status": STATUS_NEED_HUMAN_BROWSER,
                "cdp_url": fallback_cdp_url,
                "logged_in": False,
                "page_url": "",
                "error": f"{type(exc).__name__}: {exc}",
            }
        finally:
            if client is not None:
                await _close_client(client)

    fallback_cdp_url = DEFAULT_CDP_URL
    for attempt in range(2):
        client, _ = await session.ensure_ready()
        fallback_cdp_url = str(getattr(client, "cdp_url", None) or DEFAULT_CDP_URL)
        try:
            health = await _maybe_await(client.check_health())
            result = _health_result_to_dict(health, fallback_cdp_url)
            if attempt == 0 and _is_transport_failure(
                result["status"], result.get("error"), client, session
            ):
                LOGGER.warning("Persistent health saw transport failure; resetting CDP session")
                await session.reset()
                continue
            return result
        except Exception as exc:
            LOGGER.warning("Persistent gemini_web_health failed (attempt=%d): %s", attempt + 1, exc)
            await session.reset()
            if attempt == 1:
                return {
                    "status": STATUS_NEED_HUMAN_BROWSER,
                    "cdp_url": fallback_cdp_url,
                    "logged_in": False,
                    "page_url": "",
                    "error": f"{type(exc).__name__}: {exc}",
                }
    return {
        "status": STATUS_NEED_HUMAN_BROWSER,
        "cdp_url": fallback_cdp_url,
        "logged_in": False,
        "page_url": "",
        "error": "Health check failed after reconnect",
    }


async def run_dispatch(
    mode: str,
    prompt: str,
    timeout_sec: int = DEFAULT_DISPATCH_TIMEOUT_SEC,
    new_chat: bool = True,
    chat_url: Optional[str] = None,
    model_preference: str = DEFAULT_MODEL_PREFERENCE,
    model_priority: Optional[str] = None,
    *,
    client_factory: Optional[Callable[[], Any]] = None,
    dispatcher_factory: Optional[Callable[[Any], Any]] = None,
    session: Optional[_PersistentBridgeSession] = None,
) -> dict[str, Any]:
    """Run a single-flight dispatch using injected factories or persistent warm session."""
    parsed_priority = (
        [item.strip() for item in str(model_priority).split(",") if item.strip()]
        if model_priority
        else None
    )
    use_persistent = (
        session is not None and client_factory is None and dispatcher_factory is None
    )

    if use_persistent:
        assert session is not None
        for attempt in range(2):
            client, dispatcher = await session.ensure_ready()
            try:
                result = await _maybe_await(
                    dispatcher.dispatch(
                        mode=mode,
                        prompt=prompt,
                        timeout_sec=timeout_sec,
                        new_chat=new_chat,
                        chat_url=chat_url,
                        model_preference=model_preference,
                        model_priority=parsed_priority,
                    )
                )
                projected = _dispatch_result_to_dict(result, fallback_mode=str(mode))
                if attempt == 0 and _is_transport_failure(
                    projected["status"], projected.get("error"), client, session
                ):
                    LOGGER.warning(
                        "Persistent dispatch returned transport error (%s); resetting CDP session and retrying once",
                        projected.get("error"),
                    )
                    await session.reset()
                    continue
                return projected
            except Exception as exc:
                LOGGER.warning("Persistent dispatch failed (attempt=%d): %s", attempt + 1, exc)
                await session.reset()
                if attempt == 1:
                    return {
                        "status": STATUS_ERROR,
                        "mode": str(mode),
                        "text": "",
                        "media_files": [],
                        "error": f"{type(exc).__name__}: {exc}",
                        "chat_url": "",
                        "active_model": "",
                        "timings_ms": {},
                    }

    client: Any = None
    try:
        if dispatcher_factory is not None:
            # Prefer a zero-argument or client-aware injected dispatcher factory.
            try:
                dispatcher = dispatcher_factory(None)  # type: ignore[call-arg]
            except TypeError:
                dispatcher = dispatcher_factory()  # type: ignore[call-arg]
        else:
            client = (client_factory or (lambda: GeminiCDPClient()))()
            dispatcher = GeminiDispatcher(
                client,
                selector_store=getattr(client, "selector_store", None),
                poll_interval_sec=0.2,
                lock_caller="mcp_server",
            )
        try:
            result = await _maybe_await(
                dispatcher.dispatch(
                    mode=mode,
                    prompt=prompt,
                    timeout_sec=timeout_sec,
                    new_chat=new_chat,
                    chat_url=chat_url,
                    model_preference=model_preference,
                    model_priority=parsed_priority,
                )
            )
        except TypeError:
            try:
                result = await _maybe_await(
                    dispatcher.dispatch(
                        mode=mode,
                        prompt=prompt,
                        timeout_sec=timeout_sec,
                        new_chat=new_chat,
                        chat_url=chat_url,
                        model_preference=model_preference,
                    )
                )
            except TypeError:
                result = await _maybe_await(
                    dispatcher.dispatch(mode=mode, prompt=prompt, timeout_sec=timeout_sec)
                )
        return _dispatch_result_to_dict(result, fallback_mode=str(mode))
    except Exception as exc:
        LOGGER.warning("gemini_web_dispatch failed: %s", exc)
        return {
            "status": STATUS_ERROR,
            "mode": str(mode),
            "text": "",
            "media_files": [],
            "error": f"{type(exc).__name__}: {exc}",
            "chat_url": "",
            "active_model": "",
            "timings_ms": {},
        }
    finally:
        if client is not None:
            await _close_client(client)


def create_server(
    *,
    client_factory: Optional[Callable[[], Any]] = None,
    dispatcher_factory: Optional[Callable[[Any], Any]] = None,
) -> Any:
    """Create the FastMCP/MCPServer instance with persistent CDP session support."""
    if _MCPServer is None:  # pragma: no cover
        raise RuntimeError(
            "The official 'mcp' Python SDK is not installed. "
            "Install requirements.txt into gemini_web_bridge/.venv first."
        )

    warm_session = (
        _PersistentBridgeSession()
        if client_factory is None and dispatcher_factory is None
        else None
    )

    server = _MCPServer(
        name=SERVER_NAME,
        instructions=(
            "Local Chrome CDP bridge for Gemini Web. Use gemini_web_health before "
            "dispatching, and gemini_web_dispatch for prompt/image/video tasks."
        ),
    )

    @server.tool(
        name="gemini_web_health",
        description=(
            "Check local Chrome CDP connectivity and Gemini Web login/verification "
            "state. Read-only; never returns cookies or credentials."
        ),
    )
    async def gemini_web_health() -> dict[str, Any]:
        return await run_health_check(client_factory=client_factory, session=warm_session)

    @server.tool(
        name="gemini_web_dispatch",
        description=(
            "Dispatch a prompt, image, or video task to the logged-in Gemini Web tab "
            "in the local debug Chrome and return structured text and media paths."
        ),
    )
    async def gemini_web_dispatch(
        mode: str,
        prompt: str,
        timeout_sec: int = DEFAULT_DISPATCH_TIMEOUT_SEC,
        new_chat: bool = True,
        chat_url: Optional[str] = None,
        model_preference: str = DEFAULT_MODEL_PREFERENCE,
        model_priority: Optional[str] = None,
    ) -> dict[str, Any]:
        return await run_dispatch(
            mode=mode,
            prompt=prompt,
            timeout_sec=timeout_sec,
            new_chat=new_chat,
            chat_url=chat_url,
            model_preference=model_preference,
            model_priority=model_priority,
            client_factory=client_factory,
            dispatcher_factory=dispatcher_factory,
            session=warm_session,
        )

    return server


def main() -> None:
    """Run the stdio MCP server with logging strictly restricted to UTF-8 stderr."""
    reconfigure = getattr(sys.stderr, "reconfigure", None)
    if callable(reconfigure):
        with suppress(AttributeError, OSError, ValueError):
            reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="[gemini-web-bridge] %(levelname)s %(name)s: %(message)s",
        force=True,
    )
    server = create_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
