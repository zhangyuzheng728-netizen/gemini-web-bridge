"""Standalone CLI matching the Gemini Web Bridge MCP tool parameters."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
import json
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

if __package__ in (None, ""):
    # Avoid this directory shadowing stdlib modules such as ``selectors``.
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

    from gemini_web_bridge.cdp_client import GeminiCDPClient, validate_local_cdp_url
    from gemini_web_bridge.dispatcher import GeminiDispatcher
    from gemini_web_bridge.models import (
        BridgeConfig,
        DEFAULT_CDP_URL,
        DEFAULT_OUTPUTS_DIR,
        DEFAULT_SELECTORS_PATH,
        STATUS_DRY_RUN,
        STATUS_OK,
        VALID_MODES,
    )
    from gemini_web_bridge.selectors import SelectorConfigError, SelectorStore
else:
    from .cdp_client import GeminiCDPClient, validate_local_cdp_url
    from .dispatcher import GeminiDispatcher
    from .models import (
        BridgeConfig,
        DEFAULT_CDP_URL,
        DEFAULT_OUTPUTS_DIR,
        DEFAULT_SELECTORS_PATH,
        STATUS_DRY_RUN,
        STATUS_OK,
        VALID_MODES,
    )
    from .selectors import SelectorConfigError, SelectorStore


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cli.py",
        description=(
            "Dispatch prompt/image/video tasks to a locally logged-in Gemini Web "
            "tab through Playwright CDP."
        ),
    )
    parser.add_argument(
        "--mode",
        choices=list(VALID_MODES),
        default=None,
        help="Task mode: prompt, image, or video.",
    )
    parser.add_argument(
        "--prompt",
        default=None,
        help="Prompt text sent to Gemini Web.",
    )
    parser.add_argument(
        "--timeout-sec",
        type=int,
        default=None,
        help="Maximum seconds to wait for generation (default: 30 for prompt, 300 for media).",
    )
    chat_group = parser.add_mutually_exclusive_group()
    chat_group.add_argument(
        "--new-chat",
        dest="new_chat",
        action="store_true",
        default=True,
        help="Start a clean chat on https://gemini.google.com/app before dispatching (default).",
    )
    chat_group.add_argument(
        "--keep-chat",
        dest="new_chat",
        action="store_false",
        help="Continue in the current or --chat-url conversation without starting a new chat.",
    )
    parser.add_argument(
        "--chat-url",
        default=None,
        help="Optional Gemini chat URL to resume before dispatching.",
    )
    parser.add_argument(
        "--model-pref",
        choices=["fast", "pro", "thinking", "auto"],
        default="fast",
        help="Preferred model tier: fast, pro, thinking, or auto (default: fast).",
    )
    parser.add_argument(
        "--model-priority",
        default=None,
        help="Optional comma-separated model keyword priority list (e.g. 'Pro,Thinking').",
    )
    parser.add_argument(
        "--health",
        action="store_true",
        help="Only run the read-only CDP/login health check and print JSON.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate arguments, CDP URL, selectors, and output path without I/O.",
    )
    parser.add_argument(
        "--cdp-url",
        default=DEFAULT_CDP_URL,
        help=f"Local Chrome CDP endpoint (default: {DEFAULT_CDP_URL}).",
    )
    parser.add_argument(
        "--selectors",
        default=str(DEFAULT_SELECTORS_PATH),
        help=f"Path to selectors.json (default: {DEFAULT_SELECTORS_PATH}).",
    )
    parser.add_argument(
        "--outputs-dir",
        default=str(DEFAULT_OUTPUTS_DIR),
        help=f"Directory for downloaded media (default: {DEFAULT_OUTPUTS_DIR}).",
    )
    return parser


def _configure_utf8_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 on Windows to avoid GBK encode crashes."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with suppress(AttributeError, OSError, ValueError):
                reconfigure(encoding="utf-8", errors="replace")


def _emit_json(payload: dict[str, Any], *, stream: Any = None) -> None:
    target = stream if stream is not None else sys.stdout
    try:
        print(json.dumps(payload, ensure_ascii=False), file=target, flush=True)
    except UnicodeEncodeError:
        print(json.dumps(payload, ensure_ascii=True), file=target, flush=True)


def _dry_run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if args.mode is None:
        parser.error("--mode is required unless --health is used")
    if args.prompt is None or not args.prompt.strip():
        parser.error("--prompt must be a non-empty string")
    effective_timeout = (
        args.timeout_sec
        if args.timeout_sec is not None
        else (30 if args.mode == "prompt" else 300)
    )
    if effective_timeout <= 0:
        parser.error("--timeout-sec must be greater than 0")

    try:
        cdp_url = validate_local_cdp_url(args.cdp_url)
    except ValueError as exc:
        parser.error(str(exc))

    selectors_path = Path(args.selectors).expanduser()
    try:
        SelectorStore(path=selectors_path).all()
    except SelectorConfigError as exc:
        parser.error(f"invalid selectors file: {exc}")

    outputs_dir = Path(args.outputs_dir).expanduser().resolve()
    # Validate path resolution only; do not create directories in dry-run mode.
    _ = BridgeConfig(
        cdp_url=cdp_url,
        outputs_dir=outputs_dir,
        selectors_path=selectors_path,
    )
    payload = {
        "status": STATUS_DRY_RUN,
        "mode": args.mode,
        "text": args.prompt.strip(),
        "media_files": [],
        "error": "",
        "chat_url": str(args.chat_url or ""),
        "active_model": "",
        "timings_ms": {},
    }
    _emit_json(payload)
    return 0


async def _run_health(args: argparse.Namespace) -> dict[str, Any]:
    try:
        cdp_url = validate_local_cdp_url(args.cdp_url)
    except ValueError as exc:
        return {
            "status": "NEED_HUMAN_BROWSER",
            "cdp_url": str(args.cdp_url),
            "logged_in": False,
            "page_url": "",
            "error": str(exc),
        }
    client = GeminiCDPClient(
        cdp_url=cdp_url,
        selectors_path=Path(args.selectors).expanduser(),
    )
    try:
        health = await client.check_health()
        return {
            "status": health.status.value
            if hasattr(health.status, "value")
            else str(health.status),
            "cdp_url": str(health.cdp_url or cdp_url),
            "logged_in": bool(health.logged_in),
            "page_url": str(health.page_url or ""),
            "error": health.error,
        }
    except Exception as exc:
        return {
            "status": "NEED_HUMAN_BROWSER",
            "cdp_url": cdp_url,
            "logged_in": False,
            "page_url": "",
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        with suppress(Exception):
            await client.close()


async def _run_dispatch(args: argparse.Namespace) -> dict[str, Any]:
    if args.mode is None:
        return {
            "status": "ERROR",
            "mode": "",
            "text": "",
            "media_files": [],
            "error": "--mode is required",
            "chat_url": "",
            "active_model": "",
        }
    if args.prompt is None or not args.prompt.strip():
        return {
            "status": "ERROR",
            "mode": str(args.mode),
            "text": "",
            "media_files": [],
            "error": "--prompt must be a non-empty string",
            "chat_url": "",
            "active_model": "",
        }
    effective_timeout = (
        args.timeout_sec
        if args.timeout_sec is not None
        else (30 if args.mode == "prompt" else 300)
    )
    if effective_timeout <= 0:
        return {
            "status": "ERROR",
            "mode": str(args.mode),
            "text": "",
            "media_files": [],
            "error": "--timeout-sec must be greater than 0",
            "chat_url": "",
            "active_model": "",
            "timings_ms": {},
        }

    selectors_path = Path(args.selectors).expanduser()
    outputs_dir = Path(args.outputs_dir).expanduser().resolve()
    try:
        client = GeminiCDPClient(
            cdp_url=args.cdp_url,
            selectors_path=selectors_path,
        )
    except Exception as exc:
        return {
            "status": "ERROR",
            "mode": str(args.mode),
            "text": "",
            "media_files": [],
            "error": f"{type(exc).__name__}: {exc}",
            "chat_url": "",
            "active_model": "",
        }
    try:
        dispatcher = GeminiDispatcher(
            client,
            selector_store=client.selector_store,
            outputs_dir=outputs_dir,
            poll_interval_sec=0.2,
            lock_caller="cli",
        )
        raw_priority = getattr(args, "model_priority", None)
        model_priority = (
            [item.strip() for item in str(raw_priority).split(",") if item.strip()]
            if raw_priority
            else None
        )
        result = await dispatcher.dispatch(
            mode=args.mode,
            prompt=args.prompt,
            timeout_sec=effective_timeout,
            new_chat=bool(getattr(args, "new_chat", True)),
            chat_url=getattr(args, "chat_url", None),
            model_preference=str(getattr(args, "model_pref", "fast")),
            model_priority=model_priority,
        )
        return result.to_dict()
    except Exception as exc:
        return {
            "status": "ERROR",
            "mode": str(args.mode),
            "text": "",
            "media_files": [],
            "error": f"{type(exc).__name__}: {exc}",
            "chat_url": "",
            "active_model": "",
        }
    finally:
        with suppress(Exception):
            await client.close()


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_utf8_stdio()
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.dry_run:
        return _dry_run(args, parser)

    if args.health:
        payload = asyncio.run(_run_health(args))
        _emit_json(payload)
        return 0 if payload.get("status") == STATUS_OK else 1

    payload = asyncio.run(_run_dispatch(args))
    _emit_json(payload)
    return 0 if payload.get("status") == STATUS_OK else 1


if __name__ == "__main__":
    raise SystemExit(main())
