"""Single-flight Gemini Web task dispatcher, DOM stability waiter, and media capture."""

from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import hashlib
from html.parser import HTMLParser
import json
import logging
import math
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import unquote_to_bytes, urlsplit

if os.name == "nt":  # pragma: no cover - platform branch
    import msvcrt
    fcntl = None  # type: ignore[assignment]
else:  # pragma: no cover - platform branch
    msvcrt = None  # type: ignore[assignment]
    import fcntl

from .cdp_client import (
    GeminiCDPClient,
    _CAPTCHA_OR_RATE_LIMIT_RE,
    _is_accounts_redirect_url,
    _is_google_sorry_url,
    _maybe_await,
    _read_page_text_async,
    bring_page_to_front_async,
    find_first_visible_async,
)
from .models import (
    BridgeConfig,
    BridgeMode,
    DEFAULT_OUTPUTS_DIR,
    DEFAULT_SELECTORS_PATH,
    DispatchResult,
    Mode,
    STATUS_ERROR,
    STATUS_NEED_HUMAN_BROWSER,
    STATUS_OK,
    STATUS_TIMEOUT,
    VALID_MODES,
    _enum_or_str,
)
from .selectors import SelectorConfigError, SelectorStore

_IMAGE_INTENT_RE = re.compile(
    r"(image|picture|photo|draw|illustrat|render|paint|图片|图像|画|生成图)",
    re.IGNORECASE,
)
_VIDEO_INTENT_RE = re.compile(
    r"(video|clip|animation|movie|footage|视频|动画|短片)",
    re.IGNORECASE,
)
_CODE_LANG_RE = re.compile(r"(?:^|\s)(?:language|lang)-([A-Za-z0-9_+#.-]+)")
_DATA_URI_RE = re.compile(r"^data:([^;,]*)(;base64)?,(.*)$", re.IGNORECASE | re.DOTALL)
_WINDOWS_RESERVED_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MATERIAL_ICON_LIGATURES_RE = re.compile(
    r"\b(?:keyboard_arrow_down|expand_more|arrow_drop_down)\b",
    re.IGNORECASE,
)

SOFT_ERROR_MAX_LEN = 220
_SOFT_ERROR_PHRASES: tuple[str, ...] = (
    "i'm having a hard time fulfilling your request",
    "i am having a hard time fulfilling your request",
    "i encountered an error doing what you asked",
    "i seem to be encountering an error",
    "something went wrong",
    "i can't help with that",
    "i cannot help with that",
    "i can't assist with that",
    "i cannot assist with that",
    "i'm unable to fulfill your request",
    "i am unable to fulfill your request",
    "i cannot fulfill this request",
    "i'm unable to help with that",
    "i'm not able to help with that",
    "there was an error generating a response",
    "unable to process your request",
    "as a language model, i can't",
    "as an ai language model",
    "我只是一个语言模型",
    "理解不了这个问题",
    "抱歉，我无法完成这个请求",
    "抱歉，我无法满足你的请求",
    "抱歉，我无法回答这个问题",
    "我无法协助处理此请求",
    "暂时无法处理您的请求",
)
_PAGE_ERROR_TEXT_RE = re.compile(
    r"(?:error|failed|something went wrong|unable to|hard time fulfilling|try again|出错|失败|无法|异常|重试)",
    re.IGNORECASE,
)

DEFAULT_GEMINI_APP_URL = "https://gemini.google.com/app"
DEFAULT_BRIDGE_LOCK_PATH = Path(__file__).resolve().parent / ".bridge.lock"
DEFAULT_LOCK_TIMEOUT_SEC = 300.0
DEFAULT_LOCK_STALE_TTL_SEC = 360.0
DEFAULT_DISPATCH_TIMEOUT_SEC = 30.0
DEFAULT_MIN_STABLE_SEC = 1.2
DEFAULT_ACTION_BAR_STABLE_SEC = 0.3
STATUS_RATE_LIMITED = "RATE_LIMITED"
ERROR_CODE_WEB_COOLDOWN = "WEB_COOLDOWN_ACTIVE"
DEFAULT_CIRCUIT_FREEZE_THRESHOLD = 2
DEFAULT_CIRCUIT_COOLDOWN_SEC = 30.0
DEFAULT_STOP_REST_SEC = 2.5
_CIRCUIT_COOLDOWN_ENV = "GEMINI_WEB_COOLDOWN_SEC"
_BUILTIN_THINKING_BLOCK_SELECTORS: tuple[str, ...] = (
    "[data-testid='chat-thought-card']",
    "[data-testid='chat-turn-thinking']",
    "[data-testid='thinking-dots-animation']",
)
_BUILTIN_THINKING_INDICATOR_SELECTORS: tuple[str, ...] = (
    "[data-testid='chat-turn-thinking']",
    "[data-testid='thinking-dots-animation']",
)
_BUILTIN_ACTION_BAR_SELECTORS: tuple[str, ...] = (
    "[data-testid='chat-response-action-bar']",
    "[data-test-id='chat-response-action-bar']",
)
_THINKING_PLACEHOLDER_RE = re.compile(
    r"^(?:正在思考|思考中|thinking)(?:[.…·\s]*)$",
    re.IGNORECASE,
)


def _merge_selectors(primary: Sequence[str], extra: Sequence[str]) -> tuple[str, ...]:
    merged: list[str] = []
    for seq in (primary, extra):
        for sel in seq:
            if sel and sel not in merged:
                merged.append(sel)
    return tuple(merged)


def _is_thinking_placeholder(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return True
    return _THINKING_PLACEHOLDER_RE.match(stripped) is not None
DEFAULT_MODEL_TIERS: tuple[str, ...] = (
    "pro",
    "thinking",
    "deep think",
    "advanced",
    "ultra",
    "neon",
)
DEFAULT_FAST_MODEL_TIERS: tuple[str, ...] = (
    "自动",
    "auto",
    "flash",
    "fast",
    "helium",
    "日常帮助",
    "快速",
)
VALID_MODEL_PREFERENCES: tuple[str, ...] = ("fast", "pro", "thinking", "auto")

logger = logging.getLogger(__name__)


_HIGH_OR_MED_THINKING_RE = re.compile(
    r"(?:^|[\s\-_（(])(?:高|中|high|medium)(?:$|[\s\-_）)])",
    re.IGNORECASE,
)


def _has_high_or_medium_thinking(label: str) -> bool:
    return bool(label and _HIGH_OR_MED_THINKING_RE.search(label))


def _is_pid_alive(pid: int) -> bool:
    """Return True if process PID appears alive (Windows OpenProcess / POSIX signal 0)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            process_query_limited_info = 0x1000
            handle = kernel32.OpenProcess(process_query_limited_info, False, pid)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) == 0:
                    return False
                # STILL_ACTIVE == 259
                return exit_code.value == 259
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def clean_model_label(raw: str) -> str:
    """Strip Material Icon ligature words and extra whitespace from model labels."""
    if not isinstance(raw, str):
        return ""
    cleaned = _MATERIAL_ICON_LIGATURES_RE.sub(" ", raw)
    return " ".join(cleaned.split())


def detect_soft_error(text: str) -> Optional[str]:
    """Return matched soft-error phrase if text is a short Gemini Web refusal/error."""
    stripped = (text or "").strip()
    if not stripped or len(stripped) > SOFT_ERROR_MAX_LEN:
        return None
    normalized = stripped.replace("\u2018", "'").replace("\u2019", "'")
    lowered = " ".join(normalized.lower().split())
    for phrase in _SOFT_ERROR_PHRASES:
        if phrase in lowered:
            return phrase
    return None

_STRIP_THINKING_AND_GET_HTML_JS = """
(el, selectors) => {
  const clone = el.cloneNode(true);
  if (Array.isArray(selectors)) {
    for (const sel of selectors) {
      if (!sel) continue;
      try {
        clone.querySelectorAll(sel).forEach((node) => node.remove());
      } catch (e) {
        // ignore unsupported selector syntax in querySelectorAll
      }
    }
  }
  return clone.innerHTML || '';
}
"""


@dataclass(frozen=True)
class BridgeDispatchResult(DispatchResult):
    """Backward-compatible DispatchResult extended with chat_url, active_model, and timings_ms."""

    chat_url: str = ""
    active_model: str = ""
    timings_ms: dict[str, Any] = field(default_factory=dict)
    error_code: str = ""
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        data["chat_url"] = str(self.chat_url or "")
        data["active_model"] = str(self.active_model or "")
        data["timings_ms"] = dict(self.timings_ms or {})
        if self.error_code:
            data["error_code"] = str(self.error_code)
        if self.message:
            data["message"] = str(self.message)
        return data


def _resolve_circuit_cooldown_sec(explicit: Optional[float]) -> float:
    if explicit is not None and not isinstance(explicit, bool):
        val = float(explicit)
        if math.isfinite(val) and val > 0:
            return val
    raw_env = os.environ.get(_CIRCUIT_COOLDOWN_ENV, "").strip()
    if raw_env:
        with suppress(ValueError):
            val = float(raw_env)
            if math.isfinite(val) and val > 0:
                return val
    return DEFAULT_CIRCUIT_COOLDOWN_SEC


class _FreezeCircuitBreaker:
    """Cross-process JSON circuit breaker cooling down Gemini Web after consecutive freezes."""

    def __init__(
        self,
        circuit_path: Optional[Path | str],
        *,
        threshold: int = DEFAULT_CIRCUIT_FREEZE_THRESHOLD,
        cooldown_sec: Optional[float] = None,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.circuit_path = Path(circuit_path) if circuit_path is not None else None
        self.threshold = max(1, int(threshold))
        self._explicit_cooldown_sec = cooldown_sec
        self._wall_clock = wall_clock

    def _effective_cooldown_sec(self) -> float:
        return _resolve_circuit_cooldown_sec(self._explicit_cooldown_sec)

    def _read_state(self) -> dict[str, Any]:
        default: dict[str, Any] = {"consecutive_freezes": 0, "cooldown_until": 0.0}
        if self.circuit_path is None or not self.circuit_path.is_file():
            return default
        try:
            data = json.loads(self.circuit_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return default
        if not isinstance(data, dict):
            return default
        raw_cnt = data.get("consecutive_freezes", 0)
        raw_until = data.get("cooldown_until", 0.0)
        cnt = raw_cnt if isinstance(raw_cnt, int) and not isinstance(raw_cnt, bool) and raw_cnt >= 0 else 0
        until = (
            float(raw_until)
            if isinstance(raw_until, (int, float))
            and not isinstance(raw_until, bool)
            and math.isfinite(float(raw_until))
            and float(raw_until) >= 0
            else 0.0
        )
        return {"consecutive_freezes": cnt, "cooldown_until": until}

    def _write_state(self, state: dict[str, Any]) -> None:
        if self.circuit_path is None:
            return
        tmp_path: Optional[Path] = None
        try:
            self.circuit_path.parent.mkdir(parents=True, exist_ok=True)
            serialized = json.dumps(state, ensure_ascii=False)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{self.circuit_path.name}.",
                suffix=".tmp",
                dir=str(self.circuit_path.parent),
            )
            tmp_path = Path(tmp_name)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(serialized)
                fh.flush()
            os.replace(tmp_path, self.circuit_path)
        except OSError:
            if tmp_path is not None:
                with suppress(OSError):
                    tmp_path.unlink(missing_ok=True)

    def check_cooldown(self) -> tuple[bool, int]:
        """Return (in_cooldown, remaining_sec); resets state automatically once expired."""
        state = self._read_state()
        now = float(self._wall_clock())
        until = float(state["cooldown_until"])
        if until > now:
            return True, max(1, math.ceil(until - now))
        if until > 0.0:
            self._write_state({"consecutive_freezes": 0, "cooldown_until": 0.0})
        return False, 0

    def record_success(self) -> None:
        state = self._read_state()
        if state["consecutive_freezes"] or state["cooldown_until"]:
            self._write_state({"consecutive_freezes": 0, "cooldown_until": 0.0})

    def record_freeze_or_timeout(self) -> tuple[int, float]:
        state = self._read_state()
        count = int(state["consecutive_freezes"]) + 1
        until = 0.0
        if count >= self.threshold:
            until = float(self._wall_clock()) + self._effective_cooldown_sec()
            logger.warning(
                "Freeze circuit breaker OPEN (consecutive_freezes=%d, cooldown_sec=%.1f)",
                count,
                until - float(self._wall_clock()),
            )
        self._write_state({"consecutive_freezes": count, "cooldown_until": until})
        return count, until


class CrossProcessFileLock:
    """Cross-process exclusive file lock with zombie-lock PID/TTL self-healing."""

    def __init__(
        self,
        lock_path: Path | str = DEFAULT_BRIDGE_LOCK_PATH,
        *,
        timeout_sec: float = DEFAULT_LOCK_TIMEOUT_SEC,
        poll_interval_sec: float = 0.15,
        caller: str = "",
        stale_ttl_sec: float = DEFAULT_LOCK_STALE_TTL_SEC,
    ) -> None:
        self.lock_path = Path(lock_path)
        self.meta_path = self.lock_path.with_name(f"{self.lock_path.name}.meta")
        self.timeout_sec = max(0.0, float(timeout_sec))
        self.poll_interval_sec = max(0.01, float(poll_interval_sec))
        self.caller = str(caller or "")
        self.stale_ttl_sec = max(1.0, float(stale_ttl_sec))
        self._fh: Any = None
        self._locked = False

    def _read_meta(self) -> Optional[dict[str, Any]]:
        if not self.meta_path.is_file():
            return None
        try:
            data = json.loads(self.meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _write_meta(self) -> None:
        payload = {
            "pid": os.getpid(),
            "caller": self.caller,
            "acquired_at": time.time(),
        }
        with suppress(OSError):
            self.meta_path.write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

    def _clear_meta(self) -> None:
        with suppress(OSError):
            self.meta_path.unlink(missing_ok=True)

    def is_lock_stale(self) -> tuple[bool, str]:
        """Return (is_stale, reason) based on lock metadata PID liveness and TTL."""
        meta = self._read_meta()
        if meta is None:
            return False, ""
        pid = meta.get("pid")
        acquired_at = meta.get("acquired_at")
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and not _is_pid_alive(pid):
            return True, f"dead_pid={pid}"
        if isinstance(acquired_at, (int, float)) and not isinstance(acquired_at, bool):
            age = time.time() - float(acquired_at)
            if age > self.stale_ttl_sec:
                return True, f"expired_ttl_age={age:.1f}s"
        return False, ""

    def check_and_recover_stale_lock(self) -> bool:
        """Clear stale metadata (and unlockable dead-PID lock file) when detected."""
        stale, reason = self.is_lock_stale()
        if not stale:
            return False
        logger.warning(
            "Recovering stale bridge lock %s (%s)",
            self.lock_path,
            reason,
        )
        self._clear_meta()
        if "dead_pid=" in reason:
            with suppress(OSError):
                self.lock_path.unlink(missing_ok=True)
        return True

    def _open_lock_handle(self) -> Any:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, "a+b")  # noqa: SIM115
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"0")
            fh.flush()
        return fh

    def _try_lock_handle(self, fh: Any) -> bool:
        try:
            fh.seek(0)
            if os.name == "nt" and msvcrt is not None:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            elif fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def acquire(self, timeout_sec: Optional[float] = None) -> None:
        effective_timeout = self.timeout_sec if timeout_sec is None else max(0.0, float(timeout_sec))
        self.check_and_recover_stale_lock()
        fh = self._open_lock_handle()
        try:
            deadline = time.monotonic() + effective_timeout
            while True:
                if self._try_lock_handle(fh):
                    self._fh = fh
                    self._locked = True
                    self._write_meta()
                    return
                if self.check_and_recover_stale_lock():
                    with suppress(Exception):
                        fh.close()
                    fh = self._open_lock_handle()
                    if self._try_lock_handle(fh):
                        self._fh = fh
                        self._locked = True
                        self._write_meta()
                        return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out after {effective_timeout:g}s waiting for bridge lock {self.lock_path}"
                    )
                time.sleep(min(self.poll_interval_sec, remaining))
        except Exception:
            with suppress(Exception):
                fh.close()
            raise

    async def acquire_async(self, timeout_sec: Optional[float] = None) -> None:
        effective_timeout = self.timeout_sec if timeout_sec is None else max(0.0, float(timeout_sec))
        self.check_and_recover_stale_lock()
        fh = self._open_lock_handle()
        try:
            deadline = time.monotonic() + effective_timeout
            while True:
                if self._try_lock_handle(fh):
                    self._fh = fh
                    self._locked = True
                    self._write_meta()
                    return
                if self.check_and_recover_stale_lock():
                    with suppress(Exception):
                        fh.close()
                    fh = self._open_lock_handle()
                    if self._try_lock_handle(fh):
                        self._fh = fh
                        self._locked = True
                        self._write_meta()
                        return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out after {effective_timeout:g}s waiting for bridge lock {self.lock_path}"
                    )
                await asyncio.sleep(min(self.poll_interval_sec, remaining))
        except Exception:
            with suppress(Exception):
                fh.close()
            raise

    def release(self) -> None:
        fh = self._fh
        self._fh = None
        if fh is None:
            self._locked = False
            return
        try:
            if self._locked:
                self._clear_meta()
                try:
                    fh.seek(0)
                    if os.name == "nt" and msvcrt is not None:
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    elif fcntl is not None:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            self._locked = False
            with suppress(Exception):
                fh.close()

    def __enter__(self) -> "CrossProcessFileLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()

    async def __aenter__(self) -> "CrossProcessFileLock":
        await self.acquire_async()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


ALLOWED_MEDIA_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".bmp",
        ".svg",
        ".mp4",
        ".webm",
        ".mov",
        ".m4v",
    }
)

MIME_TO_EXTENSION: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/svg+xml": ".svg",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-m4v": ".m4v",
}

_FETCH_MEDIA_AS_BASE64_JS = """
async (url) => {
  const resp = await fetch(url, { credentials: 'include' });
  if (!resp.ok) {
    throw new Error(`HTTP ${resp.status}`);
  }
  const contentType = resp.headers.get('content-type') || '';
  const buf = await resp.arrayBuffer();
  const bytes = new Uint8Array(buf);
  let binary = '';
  const chunkSize = 0x8000;
  for (let i = 0; i < bytes.length; i += chunkSize) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunkSize));
  }
  return {
    base64: btoa(binary),
    mimeType: contentType,
  };
}
"""

_IMAGE_ELEMENT_TO_DATA_URL_JS = """
(img) => {
  const width = img.naturalWidth || img.width;
  const height = img.naturalHeight || img.height;
  if (!width || !height) {
    return null;
  }
  const canvas = document.createElement('canvas');
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext('2d');
  if (!ctx) {
    return null;
  }
  ctx.drawImage(img, 0, 0);
  return canvas.toDataURL('image/png');
}
"""


class _MarkdownHTMLParser(HTMLParser):
    """Lightweight stdlib HTML-to-Markdown converter tailored for Gemini responses."""

    _IGNORED_TAGS = frozenset({"script", "style", "noscript", "svg", "button", "model-thoughts"})
    _HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._ignore_depth = 0
        self._in_pre = False
        self._in_code = False
        self._pre_lang = ""
        self._pre_buffer: list[str] = []
        self._list_stack: list[tuple[str, int]] = []
        self._blockquote_depth = 0
        self._link_stack: list[tuple[str, list[str]]] = []
        self._table_row: Optional[list[str]] = None
        self._table_cell: Optional[list[str]] = None

    def _emit(self, text: str) -> None:
        if not text:
            return
        if self._table_cell is not None:
            self._table_cell.append(text)
            return
        if self._link_stack:
            self._link_stack[-1][1].append(text)
            return
        self._parts.append(text)

    def _ensure_blank_line(self) -> None:
        current = "".join(self._parts)
        if not current:
            return
        if current.endswith("\n\n"):
            return
        if current.endswith("\n"):
            self._parts.append("\n")
        else:
            self._parts.append("\n\n")

    def _ensure_newline(self) -> None:
        current = "".join(self._parts)
        if current and not current.endswith("\n"):
            self._parts.append("\n")

    def _extract_code_lang(self, attrs: list[tuple[str, Optional[str]]]) -> str:
        for key, value in attrs:
            if key == "class" and value:
                match = _CODE_LANG_RE.search(value)
                if match:
                    return match.group(1)
            if key in ("data-language", "data-lang") and value:
                return value.strip()
        return ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        lower = tag.lower()
        if lower in self._IGNORED_TAGS:
            self._ignore_depth += 1
            return
        if self._ignore_depth > 0:
            return

        if lower == "pre":
            self._in_pre = True
            self._pre_lang = self._extract_code_lang(attrs)
            self._pre_buffer = []
            return

        if lower == "code":
            if self._in_pre:
                lang = self._extract_code_lang(attrs)
                if lang and not self._pre_lang:
                    self._pre_lang = lang
            else:
                self._in_code = True
                self._emit("`")
            return

        if self._in_pre:
            return

        if lower in self._HEADING_TAGS:
            level = int(lower[1])
            self._ensure_blank_line()
            self._emit("#" * level + " ")
        elif lower == "p":
            self._ensure_blank_line()
        elif lower == "br":
            self._emit("\n")
        elif lower == "hr":
            self._ensure_blank_line()
            self._emit("---")
            self._ensure_blank_line()
        elif lower in ("strong", "b"):
            self._emit("**")
        elif lower in ("em", "i"):
            self._emit("*")
        elif lower == "ul":
            if not self._list_stack:
                self._ensure_blank_line()
            self._list_stack.append(("ul", 0))
        elif lower == "ol":
            if not self._list_stack:
                self._ensure_blank_line()
            self._list_stack.append(("ol", 0))
        elif lower == "li":
            self._ensure_newline()
            indent = "  " * max(0, len(self._list_stack) - 1)
            if self._list_stack:
                list_kind, count = self._list_stack[-1]
                count += 1
                self._list_stack[-1] = (list_kind, count)
                bullet = f"{count}. " if list_kind == "ol" else "- "
            else:
                bullet = "- "
            self._emit(f"{indent}{bullet}")
        elif lower == "blockquote":
            self._ensure_blank_line()
            self._blockquote_depth += 1
        elif lower == "a":
            href = ""
            for key, value in attrs:
                if key == "href" and value:
                    href = value.strip()
                    break
            self._link_stack.append((href, []))
        elif lower == "tr":
            self._table_row = []
        elif lower in ("th", "td"):
            self._table_cell = []
        elif lower == "div":
            self._ensure_newline()

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in self._IGNORED_TAGS:
            if self._ignore_depth > 0:
                self._ignore_depth -= 1
            return
        if self._ignore_depth > 0:
            return

        if lower == "pre":
            code_body = "".join(self._pre_buffer).replace("\r\n", "\n").rstrip("\n")
            self._in_pre = False
            lang = self._pre_lang
            self._pre_lang = ""
            self._pre_buffer = []
            self._ensure_blank_line()
            self._emit(f"```{lang}\n{code_body}\n```")
            self._ensure_blank_line()
            return

        if lower == "code":
            if not self._in_pre and self._in_code:
                self._in_code = False
                self._emit("`")
            return

        if self._in_pre:
            return

        if lower in self._HEADING_TAGS or lower == "p":
            self._ensure_blank_line()
        elif lower in ("strong", "b"):
            self._emit("**")
        elif lower in ("em", "i"):
            self._emit("*")
        elif lower in ("ul", "ol"):
            if self._list_stack:
                self._list_stack.pop()
            if not self._list_stack:
                self._ensure_blank_line()
        elif lower == "li":
            self._ensure_newline()
        elif lower == "blockquote":
            self._blockquote_depth = max(0, self._blockquote_depth - 1)
            self._ensure_blank_line()
        elif lower == "a" and self._link_stack:
            href, text_parts = self._link_stack.pop()
            label = "".join(text_parts).strip()
            safe_href = href.startswith(("http://", "https://", "/"))
            if label and safe_href and label != href:
                self._emit(f"[{label}]({href})")
            elif label:
                self._emit(label)
        elif lower in ("th", "td") and self._table_cell is not None:
            cell_text = " ".join("".join(self._table_cell).split())
            self._table_cell = None
            if self._table_row is not None:
                self._table_row.append(cell_text)
        elif lower == "tr" and self._table_row is not None:
            if self._table_row:
                self._ensure_newline()
                self._emit("| " + " | ".join(self._table_row) + " |")
                self._ensure_newline()
            self._table_row = None

    def handle_data(self, data: str) -> None:
        if self._ignore_depth > 0 or not data:
            return
        if self._in_pre:
            self._pre_buffer.append(data)
            return
        if self._in_code:
            self._emit(data)
            return

        normalized = re.sub(r"[ \t\r\n]+", " ", data)
        if not normalized.strip():
            current = "".join(self._parts)
            if current and not current.endswith((" ", "\n")):
                self._emit(" ")
            return
        if self._blockquote_depth > 0:
            current = "".join(self._parts)
            if not current or current.endswith("\n"):
                self._emit("> " * self._blockquote_depth)
                normalized = normalized.lstrip()
        self._emit(normalized)

    def get_markdown(self) -> str:
        raw = "".join(self._parts).replace("\r\n", "\n")
        cleaned_lines = [line.rstrip() for line in raw.split("\n")]
        joined = "\n".join(cleaned_lines)
        joined = re.sub(r"\n{3,}", "\n\n", joined)
        return joined.strip()


def html_to_markdown(html_content: str) -> str:
    """Convert an assistant response HTML fragment into clean Markdown."""
    if not isinstance(html_content, str) or not html_content.strip():
        return ""
    parser = _MarkdownHTMLParser()
    parser.feed(html_content)
    parser.close()
    return parser.get_markdown()


def _normalize_plain_text(text: str) -> str:
    if not isinstance(text, str):
        return ""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = "\n".join(line.rstrip() for line in normalized.split("\n"))
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    return normalized.strip()


def _sniff_media_extension(data: bytes) -> str:
    """Detect common image/video extensions from magic bytes."""
    if not data:
        return ""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith(b"BM"):
        return ".bmp"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return ".mp4"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return ".webm"
    return ""


def _safe_extension_from_hint(name_or_url: str) -> str:
    if not name_or_url:
        return ""
    try:
        path_part = urlsplit(name_or_url).path if "://" in name_or_url else name_or_url
    except ValueError:
        path_part = name_or_url
    suffix = Path(path_part).suffix.lower()
    return suffix if suffix in ALLOWED_MEDIA_EXTENSIONS else ""


def sanitize_media_filename(
    index: int,
    *,
    media_kind: str,
    mime_type: str = "",
    data: bytes = b"",
    url: str = "",
    suggested_name: str = "",
) -> str:
    """Produce a deterministic, traversal-proof media filename such as media_01.png."""
    safe_index = max(1, int(index))
    ext = _sniff_media_extension(data)

    if not ext and mime_type:
        cleaned_mime = mime_type.split(";", 1)[0].strip().lower()
        ext = MIME_TO_EXTENSION.get(cleaned_mime, "")

    if not ext and url and not url.lower().startswith("data:"):
        ext = _safe_extension_from_hint(url)

    if not ext and suggested_name:
        ext = _safe_extension_from_hint(suggested_name)

    if not ext:
        ext = ".mp4" if media_kind == "video" else ".png"

    filename = f"media_{safe_index:02d}{ext}"
    if _WINDOWS_RESERVED_CHARS_RE.search(filename) or "/" in filename or "\\" in filename:
        raise ValueError(f"Unsafe generated media filename: {filename!r}")
    return filename


def resolve_contained_path(base_dir: Path, *parts: str) -> Path:
    """Resolve a child path under base_dir and reject any path-traversal attempt."""
    if not parts:
        raise ValueError("At least one relative path segment is required.")

    for part in parts:
        if not isinstance(part, str) or not part or part in (".", ".."):
            raise ValueError(f"Invalid path segment: {part!r}")
        if "/" in part or "\\" in part or "\x00" in part:
            raise ValueError(f"Path segment must not contain separators or nulls: {part!r}")
        if Path(part).is_absolute():
            raise ValueError(f"Path segment must be relative: {part!r}")

    resolved_base = base_dir.resolve()
    resolved_target = resolved_base.joinpath(*parts).resolve()
    if resolved_target == resolved_base or not resolved_target.is_relative_to(resolved_base):
        raise ValueError(
            f"Resolved path {resolved_target} escapes outputs directory {resolved_base}"
        )
    return resolved_target


def _decode_data_uri(uri: str) -> tuple[bytes, str]:
    match = _DATA_URI_RE.match(uri.strip())
    if not match:
        raise ValueError("Malformed data URI")
    mime_type = (match.group(1) or "").strip()
    is_base64 = bool(match.group(2))
    payload = match.group(3)
    if is_base64:
        return base64.b64decode(payload), mime_type
    return unquote_to_bytes(payload), mime_type


def _media_key(src: str) -> str:
    cleaned = src.strip()
    if cleaned.lower().startswith("data:"):
        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        return f"data:{digest}"
    return cleaned


@dataclass(frozen=True)
class _MediaCandidate:
    media_kind: str
    src: str
    key: str
    locator: Any


class GeminiDispatcher:
    """Single-flight dispatcher that submits prompts to Gemini Web and captures outputs."""

    def __init__(
        self,
        cdp_client: GeminiCDPClient,
        *,
        selector_store: Optional[SelectorStore] = None,
        outputs_dir: Optional[Path | str] = None,
        config: Optional[BridgeConfig] = None,
        poll_interval_sec: float = 0.2,
        stability_checks: int = 2,
        min_stable_sec: Optional[float] = None,
        stall_grace_sec: Optional[float] = None,
        no_start_grace_sec: Optional[float] = None,
        thinking_stale_grace_sec: Optional[float] = None,
        frozen_thinking_timeout_sec: Optional[float] = None,
        max_frozen_retries: int = 1,
        selector_timeout_ms: int = 5000,
        health_selector_timeout_ms: int = 2500,
        tool_selector_timeout_ms: int = 1000,
        download_timeout_ms: int = 15_000,
        lock_path: Optional[Path | str] = DEFAULT_BRIDGE_LOCK_PATH,
        lock_timeout_sec: float = DEFAULT_LOCK_TIMEOUT_SEC,
        lock_caller: str = "",
        circuit_path: Optional[Path | str] = None,
        circuit_freeze_threshold: int = DEFAULT_CIRCUIT_FREEZE_THRESHOLD,
        circuit_cooldown_sec: Optional[float] = None,
        stop_rest_sec: Optional[float] = None,
        circuit_clock: Callable[[], float] = time.time,
    ) -> None:
        self.cdp_client = cdp_client
        if selector_store is not None:
            self.selector_store = selector_store
        elif getattr(cdp_client, "selector_store", None) is not None:
            self.selector_store = cdp_client.selector_store
        else:
            resolved_selectors_path = (
                config.selectors_path if config is not None else DEFAULT_SELECTORS_PATH
            )
            self.selector_store = SelectorStore(path=resolved_selectors_path)

        if outputs_dir is not None:
            self.outputs_dir = Path(outputs_dir)
        elif config is not None:
            self.outputs_dir = config.outputs_dir
        else:
            self.outputs_dir = DEFAULT_OUTPUTS_DIR

        self.poll_interval_sec = max(0.001, float(poll_interval_sec))
        self.stability_checks = max(1, int(stability_checks))
        if min_stable_sec is None:
            self.min_stable_sec = DEFAULT_MIN_STABLE_SEC if self.poll_interval_sec >= 0.1 else 0.0
        else:
            self.min_stable_sec = max(0.0, float(min_stable_sec))
        if stall_grace_sec is None:
            self.stall_grace_sec = 3.0 if self.poll_interval_sec >= 0.1 else max(0.03, self.poll_interval_sec * 3)
        else:
            self.stall_grace_sec = max(0.0, float(stall_grace_sec))
        if no_start_grace_sec is None:
            self.no_start_grace_sec = 15.0 if self.poll_interval_sec >= 0.1 else max(0.2, self.poll_interval_sec * 20)
        else:
            self.no_start_grace_sec = max(0.0, float(no_start_grace_sec))
        if thinking_stale_grace_sec is None:
            self.thinking_stale_grace_sec = 30.0 if self.poll_interval_sec >= 0.1 else None
        else:
            self.thinking_stale_grace_sec = max(0.0, float(thinking_stale_grace_sec))
        if frozen_thinking_timeout_sec is None:
            self.frozen_thinking_timeout_sec = 28.0 if self.poll_interval_sec >= 0.1 else None
        else:
            self.frozen_thinking_timeout_sec = max(0.0, float(frozen_thinking_timeout_sec))
        self.max_frozen_retries = max(0, int(max_frozen_retries))
        self.selector_timeout_ms = max(0, int(selector_timeout_ms))
        self.health_selector_timeout_ms = max(0, int(health_selector_timeout_ms))
        self.tool_selector_timeout_ms = max(0, int(tool_selector_timeout_ms))
        self.download_timeout_ms = max(100, int(download_timeout_ms))
        self.lock_path = Path(lock_path) if lock_path is not None else None
        self.lock_timeout_sec = max(0.0, float(lock_timeout_sec))
        self.lock_caller = str(lock_caller or "")
        resolved_circuit_path = (
            Path(circuit_path)
            if circuit_path is not None
            else (
                self.lock_path.with_name(f"{self.lock_path.stem}.circuit.json")
                if (
                    self.lock_path is not None
                    and (
                        self.lock_path != DEFAULT_BRIDGE_LOCK_PATH
                        or self.poll_interval_sec >= 0.05
                    )
                )
                else None
            )
        )
        self._circuit = _FreezeCircuitBreaker(
            resolved_circuit_path,
            threshold=circuit_freeze_threshold,
            cooldown_sec=circuit_cooldown_sec,
            wall_clock=circuit_clock,
        )
        self.stop_rest_sec = (
            (DEFAULT_STOP_REST_SEC if self.poll_interval_sec >= 0.05 else 0.0)
            if stop_rest_sec is None
            else max(0.0, float(stop_rest_sec))
        )
        self._lock = asyncio.Lock()

    @staticmethod
    def _validate_inputs(
        mode: Mode | BridgeMode | str,
        prompt: str,
        timeout_sec: float,
        model_preference: str = "pro",
    ) -> tuple[str, str, float, str]:
        normalized_mode = _enum_or_str(mode).strip().lower()
        if normalized_mode not in VALID_MODES:
            raise ValueError(
                f"Invalid mode {mode!r}; expected one of {VALID_MODES}."
            )
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Prompt must be a non-empty string.")
        if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)):
            raise ValueError("timeout_sec must be a positive number.")
        timeout_val = float(timeout_sec)
        if not math.isfinite(timeout_val) or timeout_val <= 0:
            raise ValueError("timeout_sec must be greater than 0.")
        normalized_pref = str(model_preference or "pro").strip().lower()
        if normalized_pref not in VALID_MODEL_PREFERENCES:
            raise ValueError(
                f"Invalid model_preference {model_preference!r}; expected one of {VALID_MODEL_PREFERENCES}."
            )
        return normalized_mode, prompt.strip(), timeout_val, normalized_pref

    async def _run_health_check(self) -> Any:
        try:
            return await _maybe_await(
                self.cdp_client.check_health(
                    selector_timeout_ms=self.health_selector_timeout_ms
                )
            )
        except TypeError:
            return await _maybe_await(self.cdp_client.check_health())

    async def _detect_human_intervention(
        self,
        page: Any,
        selectors: Mapping[str, Sequence[str]],
    ) -> Optional[str]:
        raw_url = getattr(page, "url", "") or ""
        if _is_accounts_redirect_url(raw_url):
            return "Gemini redirected to accounts.google.com during generation."
        if _is_google_sorry_url(raw_url):
            return "Google unusual-traffic verification page detected during generation."

        login_selectors = selectors.get("login_prompt", ())
        if await find_first_visible_async(page, login_selectors, timeout_ms=0) is not None:
            return "Sign-in prompt detected during generation."

        captcha_selectors = selectors.get("captcha_or_rate_limit", ())
        if await find_first_visible_async(page, captcha_selectors, timeout_ms=0) is not None:
            return "Captcha or rate-limit element detected during generation."

        page_text = await _read_page_text_async(page)
        if page_text and _CAPTCHA_OR_RATE_LIMIT_RE.search(page_text) is not None:
            return "Captcha, verification, or rate-limit message detected during generation."

        return None

    async def _find_assistant_turns(
        self,
        page: Any,
        response_selectors: Sequence[str],
    ) -> tuple[int, Any]:
        for selector in response_selectors:
            try:
                locator = page.locator(selector)
                count = await _maybe_await(locator.count())
            except Exception:
                continue
            if isinstance(count, int) and count > 0:
                return count, locator.nth(count - 1)
        return 0, None

    async def _count_user_turns(
        self,
        page: Any,
        user_query_selectors: Sequence[str],
    ) -> int:
        best = 0
        for selector in user_query_selectors:
            try:
                locator = page.locator(selector)
                count = await _maybe_await(locator.count())
            except Exception:
                continue
            if isinstance(count, int) and count > best:
                best = count
        return best

    async def _read_raw_turn_text(self, turn_locator: Any) -> str:
        if turn_locator is None:
            return ""
        inner_text_fn = getattr(turn_locator, "inner_text", None)
        if callable(inner_text_fn):
            try:
                raw_text = await _maybe_await(inner_text_fn())
                if isinstance(raw_text, str):
                    return raw_text.strip()
            except Exception:
                pass
        return ""

    async def _extract_turn_markdown(
        self,
        turn_locator: Any,
        thinking_selectors: Sequence[str] = (),
    ) -> str:
        if turn_locator is None:
            return ""

        strip_selectors = _merge_selectors(
            _merge_selectors(thinking_selectors, _BUILTIN_THINKING_BLOCK_SELECTORS),
            _BUILTIN_ACTION_BAR_SELECTORS,
        )
        if strip_selectors:
            eval_fn = getattr(turn_locator, "evaluate", None)
            if callable(eval_fn):
                try:
                    stripped_html = await _maybe_await(
                        eval_fn(_STRIP_THINKING_AND_GET_HTML_JS, list(strip_selectors))
                    )
                    if isinstance(stripped_html, str) and stripped_html.strip():
                        converted = html_to_markdown(stripped_html)
                        if converted:
                            return "" if _is_thinking_placeholder(converted) else converted
                except Exception:
                    pass

        inner_html_fn = getattr(turn_locator, "inner_html", None)
        if callable(inner_html_fn):
            try:
                raw_html = await _maybe_await(inner_html_fn())
                if isinstance(raw_html, str) and raw_html.strip():
                    converted = html_to_markdown(raw_html)
                    if converted:
                        return "" if _is_thinking_placeholder(converted) else converted
            except Exception:
                pass

        inner_text_fn = getattr(turn_locator, "inner_text", None)
        if callable(inner_text_fn):
            try:
                raw_text = await _maybe_await(inner_text_fn())
                if isinstance(raw_text, str) and raw_text.strip():
                    normalized = _normalize_plain_text(raw_text)
                    return "" if _is_thinking_placeholder(normalized) else normalized
            except Exception:
                pass

        return ""

    async def _read_element_label(self, element: Any) -> str:
        if element is None:
            return ""
        for attr_name in ("inner_text", "text_content"):
            fn = getattr(element, attr_name, None)
            if callable(fn):
                try:
                    val = await _maybe_await(fn())
                    cleaned = clean_model_label(val) if isinstance(val, str) else ""
                    if cleaned:
                        return cleaned
                except Exception:
                    pass
        get_attr = getattr(element, "get_attribute", None)
        if callable(get_attr):
            for key in ("aria-label", "title"):
                try:
                    val = await _maybe_await(get_attr(key))
                    cleaned = clean_model_label(val) if isinstance(val, str) else ""
                    if cleaned:
                        return cleaned
                except Exception:
                    pass
        return ""

    async def _prepare_session(
        self,
        page: Any,
        *,
        new_chat: bool,
        chat_url: Optional[str],
        selectors: Optional[Mapping[str, Sequence[str]]] = None,
        force_reload: bool = False,
    ) -> str:
        """Resume chat_url or start a new chat (SPA soft click first, goto fallback or force reload)."""
        current_url = str(getattr(page, "url", "") or "").strip()
        target_url: Optional[str] = None
        if isinstance(chat_url, str) and chat_url.strip():
            cleaned_chat_url = chat_url.strip()
            if current_url != cleaned_chat_url:
                target_url = cleaned_chat_url
        elif force_reload:
            target_url = DEFAULT_GEMINI_APP_URL
        elif new_chat:
            try:
                current_path = urlsplit(current_url).path.rstrip("/") if current_url else ""
            except ValueError:
                current_path = ""
            if current_url and current_path != "/app":
                # Try fast SPA soft reset via "New chat" button before hard page.goto.
                new_chat_sels = (selectors or {}).get("new_chat_button", ())
                if new_chat_sels:
                    btn = await find_first_visible_async(page, new_chat_sels, timeout_ms=300)
                    if btn is not None:
                        try:
                            await _maybe_await(btn.click())
                            wait_deadline = time.monotonic() + (
                                0.6 if self.poll_interval_sec >= 0.05 else 0.05
                            )
                            response_sels = (selectors or {}).get("assistant_response", ())
                            composer_sels = (selectors or {}).get("composer_input", ())
                            while True:
                                now_url = str(getattr(page, "url", "") or "").strip()
                                try:
                                    now_path = urlsplit(now_url).path.rstrip("/") if now_url else ""
                                except ValueError:
                                    now_path = ""
                                if now_path == "/app":
                                    return "soft_click"
                                if response_sels:
                                    t_cnt, _ = await self._find_assistant_turns(page, response_sels)
                                    if t_cnt == 0 and (
                                        not composer_sels
                                        or await find_first_visible_async(
                                            page, composer_sels, timeout_ms=0
                                        )
                                        is not None
                                    ):
                                        return "soft_click"
                                if time.monotonic() >= wait_deadline:
                                    break
                                await asyncio.sleep(0.05)
                        except Exception:
                            pass
                target_url = DEFAULT_GEMINI_APP_URL

        if target_url:
            goto_fn = getattr(page, "goto", None)
            if callable(goto_fn):
                try:
                    await _maybe_await(goto_fn(target_url, wait_until="domcontentloaded"))
                except TypeError:
                    await _maybe_await(goto_fn(target_url))
                return "goto"
        return "noop"

    async def _detect_page_error(
        self,
        page: Any,
        selectors: Mapping[str, Sequence[str]],
    ) -> Optional[str]:
        alert_selectors = selectors.get("page_error_alert", ())
        if not alert_selectors:
            return None
        alert_el = await find_first_visible_async(page, alert_selectors, timeout_ms=0)
        if alert_el is None:
            return None
        alert_text = await self._read_element_label(alert_el)
        if alert_text and _PAGE_ERROR_TEXT_RE.search(alert_text) is not None:
            return alert_text
        return None

    async def _ensure_preferred_model(
        self,
        page: Any,
        model_preference: str,
        selectors: Mapping[str, Sequence[str]],
        model_priority: Optional[Sequence[str]] = None,
    ) -> str:
        trigger = await find_first_visible_async(
            page,
            selectors.get("model_switcher_trigger", ()),
            timeout_ms=min(1000, self.tool_selector_timeout_ms),
        )
        if trigger is None:
            logger.warning(
                "Gemini model switcher trigger not found; continuing with current page model."
            )
            return ""

        current_label = await self._read_element_label(trigger)
        explicit_priority = [
            str(kw).strip().lower()
            for kw in (model_priority or ())
            if isinstance(kw, str) and kw.strip()
        ]
        if model_preference == "auto" and not explicit_priority:
            return current_label

        configured_keywords = [
            kw.strip().lower()
            for kw in selectors.get("model_tier_keywords", ())
            if isinstance(kw, str) and kw.strip()
        ]

        priority: list[str] = []

        def _add_unique(items: Sequence[str]) -> None:
            for item in items:
                low = item.strip().lower()
                if low and low not in priority:
                    priority.append(low)

        if explicit_priority:
            _add_unique(explicit_priority)
            _add_unique(configured_keywords)
            _add_unique(DEFAULT_MODEL_TIERS)
            satisfied_tokens: tuple[str, ...] = (priority[0],)
        elif model_preference == "fast":
            _add_unique(selectors.get("fast_model_keywords", ()))
            _add_unique(DEFAULT_FAST_MODEL_TIERS)
            satisfied_tokens = ("自动", "auto", "flash", "fast")
        elif model_preference == "thinking":
            _add_unique(("thinking", "deep think", "pro", "advanced", "ultra", "neon"))
            _add_unique(configured_keywords)
            satisfied_tokens = ("thinking", "deep think")
        else:
            _add_unique(("pro",))
            _add_unique(configured_keywords)
            _add_unique(DEFAULT_MODEL_TIERS)
            satisfied_tokens = ("pro", "advanced", "ultra", "neon")

        lowered_current = current_label.lower()
        want_low_thinking = (model_preference == "fast") and not explicit_priority
        if any(tok in lowered_current for tok in satisfied_tokens):
            if want_low_thinking and _has_high_or_medium_thinking(lowered_current):
                return await self._lower_thinking_level(page, trigger, selectors, current_label)
            return current_label

        current_rank: Optional[int] = None
        for rank, kw in enumerate(priority):
            if kw in lowered_current:
                current_rank = rank
                break

        try:
            await _maybe_await(trigger.click())
            if self.poll_interval_sec >= 0.1:
                await asyncio.sleep(0.10)
            option_selectors = selectors.get("model_option_items", ())
            best_rank: Optional[int] = None
            best_item: Any = None
            best_label = ""
            for sel in option_selectors:
                try:
                    loc = page.locator(sel)
                    count = await _maybe_await(loc.count())
                except Exception:
                    continue
                if not isinstance(count, int) or count <= 0:
                    continue
                for idx in range(count):
                    item = loc.nth(idx)
                    is_vis_fn = getattr(item, "is_visible", None)
                    if callable(is_vis_fn):
                        try:
                            if not await _maybe_await(is_vis_fn()):
                                continue
                        except Exception:
                            continue
                    get_attr = getattr(item, "get_attribute", None)
                    if callable(get_attr):
                        try:
                            tid = str(await _maybe_await(get_attr("data-test-id")) or "").lower()
                            if "upsell" in tid:
                                continue
                        except Exception:
                            pass
                    label = await self._read_element_label(item)
                    if not label:
                        continue
                    low_label = label.lower()
                    if low_label.startswith("lock "):
                        continue
                    for rank, kw in enumerate(priority):
                        if kw in low_label:
                            if current_rank is not None and rank >= current_rank:
                                break
                            if best_rank is None or rank < best_rank:
                                best_rank = rank
                                best_item = item
                                best_label = label
                            break
            if best_item is not None:
                await _maybe_await(best_item.click())
                updated_label = ""
                if self.poll_interval_sec >= 0.1:
                    settle_deadline = time.monotonic() + 0.7
                    while time.monotonic() < settle_deadline:
                        await asyncio.sleep(0.08)
                        refreshed_trigger = await find_first_visible_async(
                            page,
                            selectors.get("model_switcher_trigger", ()),
                            timeout_ms=0,
                        )
                        updated_label = await self._read_element_label(refreshed_trigger or trigger)
                        if updated_label and updated_label.lower() != current_label.lower():
                            break
                    await asyncio.sleep(0.08)
                else:
                    refreshed_trigger = await find_first_visible_async(
                        page,
                        selectors.get("model_switcher_trigger", ()),
                        timeout_ms=0,
                    )
                    updated_label = await self._read_element_label(refreshed_trigger or trigger)
                chosen_label = updated_label or best_label or current_label
                if want_low_thinking and _has_high_or_medium_thinking(chosen_label):
                    return await self._lower_thinking_level(
                        page,
                        refreshed_trigger or trigger,
                        selectors,
                        chosen_label,
                    )
                return chosen_label
            if current_rank is not None:
                logger.info(
                    "Current model %r already matches priority tier (rank=%d); no higher-tier option available in menu.",
                    current_label,
                    current_rank,
                )
            else:
                logger.warning(
                    "No matching highest-tier model option found (current=%r, priority=%r); continuing.",
                    current_label,
                    priority,
                )
            # Close menu gracefully if no higher tier option was found
            keyboard = getattr(page, "keyboard", None)
            if keyboard is not None and callable(getattr(keyboard, "press", None)):
                with suppress(Exception):
                    await _maybe_await(keyboard.press("Escape"))
        except Exception as exc:
            logger.warning(
                "Model switch failed (%s: %s); continuing with %r.",
                type(exc).__name__,
                exc,
                current_label,
            )

        return current_label

    async def _lower_thinking_level(
        self,
        page: Any,
        trigger: Any,
        selectors: Mapping[str, Sequence[str]],
        current_label: str,
    ) -> str:
        """Downgrade Gemini thinking level submenu from High/Medium to Low for fast mode."""
        think_sels = (
            "[role='menuitem']:has-text('思考等级')",
            "[role='menuitem']:has-text('Thinking level')",
        )
        low_sels = (
            "[role='menuitemradio']:has-text('快速')",
            "[role='menuitemradio']:has-text('低')",
            "[role='menuitemradio']:has-text('Low')",
            "[role='menuitem']:has-text('快速')",
            "[role='menuitem']:has-text('低')",
            "[role='menuitem']:has-text('Low')",
        )
        try:
            think_item = await find_first_visible_async(page, think_sels, timeout_ms=0)
            if think_item is None:
                await _maybe_await(trigger.click())
                if self.poll_interval_sec >= 0.05:
                    await asyncio.sleep(0.15)
                think_item = await find_first_visible_async(page, think_sels, timeout_ms=300)
            if think_item is None:
                keyboard = getattr(page, "keyboard", None)
                if keyboard is not None and callable(getattr(keyboard, "press", None)):
                    with suppress(Exception):
                        await _maybe_await(keyboard.press("Escape"))
                return current_label
            hover_fn = getattr(think_item, "hover", None)
            if callable(hover_fn):
                await _maybe_await(hover_fn())
            else:
                await _maybe_await(think_item.click())
            if self.poll_interval_sec >= 0.05:
                await asyncio.sleep(0.25)
            low_item = await find_first_visible_async(page, low_sels, timeout_ms=400)
            if low_item is None:
                keyboard = getattr(page, "keyboard", None)
                if keyboard is not None and callable(getattr(keyboard, "press", None)):
                    with suppress(Exception):
                        await _maybe_await(keyboard.press("Escape"))
                return current_label
            await _maybe_await(low_item.click())
            if self.poll_interval_sec >= 0.05:
                await asyncio.sleep(0.25)
            refreshed = await find_first_visible_async(
                page,
                selectors.get("model_switcher_trigger", ()),
                timeout_ms=0,
            )
            new_label = await self._read_element_label(refreshed or trigger)
            return new_label or current_label
        except Exception as exc:
            logger.warning("Thinking-level downgrade skipped (%s: %s)", type(exc).__name__, exc)
            return current_label

    async def _extract_element_src(self, element_locator: Any, media_kind: str) -> str:
        get_attr = getattr(element_locator, "get_attribute", None)
        if callable(get_attr):
            try:
                src = await _maybe_await(get_attr("src"))
                if isinstance(src, str) and src.strip():
                    return src.strip()
            except Exception:
                pass

        if media_kind == "video":
            loc_fn = getattr(element_locator, "locator", None)
            if callable(loc_fn):
                try:
                    source_loc = loc_fn("source[src]")
                    source_count = await _maybe_await(source_loc.count())
                    if isinstance(source_count, int) and source_count > 0:
                        src = await _maybe_await(source_loc.nth(0).get_attribute("src"))
                        if isinstance(src, str) and src.strip():
                            return src.strip()
                except Exception:
                    pass

        eval_fn = getattr(element_locator, "evaluate", None)
        if callable(eval_fn):
            try:
                resolved = await _maybe_await(
                    eval_fn("(el) => el.currentSrc || el.getAttribute('src') || ''")
                )
                if isinstance(resolved, str) and resolved.strip():
                    return resolved.strip()
            except Exception:
                pass

        return ""

    async def _collect_media_candidates(
        self,
        page: Any,
        latest_turn: Any,
        selectors: Mapping[str, Sequence[str]],
        *,
        exclude_keys: Optional[set[str]] = None,
    ) -> list[_MediaCandidate]:
        excluded = exclude_keys or set()
        seen: set[str] = set()
        candidates: list[_MediaCandidate] = []

        async def _scan(scope: Any, sel_list: Sequence[str], media_kind: str) -> None:
            if scope is None:
                return
            for sel in sel_list:
                try:
                    loc = scope.locator(sel)
                    count = await _maybe_await(loc.count())
                except Exception:
                    continue
                if not isinstance(count, int) or count <= 0:
                    continue
                for idx in range(count):
                    item = loc.nth(idx)
                    src = await self._extract_element_src(item, media_kind)
                    if not src:
                        continue
                    key = _media_key(src)
                    if key in excluded or key in seen:
                        continue
                    seen.add(key)
                    candidates.append(
                        _MediaCandidate(
                            media_kind=media_kind,
                            src=src,
                            key=key,
                            locator=item,
                        )
                    )

        # Prefer latest assistant turn scope first, then page-level configured selectors
        if latest_turn is not None:
            await _scan(latest_turn, ("img[src]",), "image")
            await _scan(latest_turn, ("video[src]", "video", "video source[src]"), "video")

        await _scan(page, selectors.get("generated_images", ()), "image")
        await _scan(page, selectors.get("generated_videos", ()), "video")
        return candidates

    async def _activate_mode_and_build_prompt(
        self,
        page: Any,
        mode: str,
        prompt: str,
        selectors: Mapping[str, Sequence[str]],
    ) -> str:
        if mode == "prompt":
            return prompt

        trigger_key = "image_tool_trigger" if mode == "image" else "video_tool_trigger"
        trigger = await find_first_visible_async(
            page,
            selectors.get(trigger_key, ()),
            timeout_ms=self.tool_selector_timeout_ms,
        )
        tool_activated = False
        if trigger is not None:
            already_active = False
            get_attr = getattr(trigger, "get_attribute", None)
            if callable(get_attr):
                try:
                    pressed = await _maybe_await(get_attr("aria-pressed"))
                    selected = await _maybe_await(get_attr("aria-selected"))
                    already_active = pressed == "true" or selected == "true"
                except Exception:
                    already_active = False
            if not already_active:
                await _maybe_await(trigger.click())
            tool_activated = True

        if tool_activated:
            return prompt

        if mode == "image" and _IMAGE_INTENT_RE.search(prompt) is None:
            return f"Create an image: {prompt}"
        if mode == "video" and _VIDEO_INTENT_RE.search(prompt) is None:
            return f"Create a video: {prompt}"
        return prompt

    async def _read_composer_text(self, composer: Any, *, is_contenteditable: bool) -> Optional[str]:
        if not is_contenteditable:
            input_val_fn = getattr(composer, "input_value", None)
            if callable(input_val_fn):
                try:
                    val = await _maybe_await(input_val_fn())
                    if isinstance(val, str):
                        return val
                except Exception:
                    pass
        for attr_name in ("inner_text", "text_content"):
            fn = getattr(composer, attr_name, None)
            if callable(fn):
                try:
                    val = await _maybe_await(fn())
                    if isinstance(val, str):
                        return val
                except Exception:
                    pass
        return None

    @staticmethod
    def _composer_text_matches(actual: str, expected: str) -> bool:
        norm_actual = " ".join((actual or "").split())
        norm_expected = " ".join((expected or "").split())
        return norm_actual == norm_expected

    async def _clear_composer_selection(self, page: Any, composer: Any) -> None:
        click_fn = getattr(composer, "click", None)
        if callable(click_fn):
            with suppress(Exception):
                await _maybe_await(click_fn())
        keyboard = getattr(page, "keyboard", None)
        press_fn = getattr(keyboard, "press", None) if keyboard is not None else None
        if callable(press_fn):
            try:
                await _maybe_await(press_fn("Control+A"))
                await _maybe_await(press_fn("Backspace"))
                return
            except Exception:
                pass
        comp_press = getattr(composer, "press", None)
        if callable(comp_press):
            try:
                await _maybe_await(comp_press("Control+A"))
                await _maybe_await(comp_press("Backspace"))
            except Exception:
                pass

    async def _fill_composer(self, page: Any, composer: Any, text: str) -> None:
        click_fn = getattr(composer, "click", None)
        if callable(click_fn):
            with suppress(Exception):
                await _maybe_await(click_fn())

        is_contenteditable = False
        eval_fn = getattr(composer, "evaluate", None)
        if callable(eval_fn):
            try:
                info = await _maybe_await(
                    eval_fn(
                        "(el) => ({ tag: (el.tagName || '').toLowerCase(), "
                        "isContentEditable: Boolean(el.isContentEditable) || "
                        "el.getAttribute('contenteditable') === 'true' })"
                    )
                )
                if isinstance(info, dict):
                    is_contenteditable = bool(info.get("isContentEditable"))
            except Exception:
                pass
        else:
            get_attr = getattr(composer, "get_attribute", None)
            if callable(get_attr):
                try:
                    ce = await _maybe_await(get_attr("contenteditable"))
                    is_contenteditable = str(ce or "").lower() == "true"
                except Exception:
                    pass

        keyboard = getattr(page, "keyboard", None)
        insert_fn = getattr(keyboard, "insert_text", None) if keyboard is not None else None
        kbd_type_fn = getattr(keyboard, "type", None) if keyboard is not None else None
        comp_type_fn = getattr(composer, "type", None)
        fill_fn = getattr(composer, "fill", None)

        if is_contenteditable:
            # Quill / contenteditable editors ignore or desync on Playwright fill().
            # Use real keyboard input so Angular/Quill updates internal state and enables Send.
            injected = False
            if callable(insert_fn):
                await self._clear_composer_selection(page, composer)
                await _maybe_await(insert_fn(text))
                injected = True
            elif callable(comp_type_fn):
                await self._clear_composer_selection(page, composer)
                await _maybe_await(comp_type_fn(text))
                injected = True
            elif callable(kbd_type_fn):
                await self._clear_composer_selection(page, composer)
                await _maybe_await(kbd_type_fn(text))
                injected = True
            elif callable(fill_fn):
                await _maybe_await(fill_fn(text))
                injected = True

            if not injected:
                raise RuntimeError("Composer element does not support keyboard insert, type, or fill.")

            actual = await self._read_composer_text(composer, is_contenteditable=True)
            if actual is not None and not self._composer_text_matches(actual, text):
                # Retry once using character-by-character typing
                if callable(comp_type_fn):
                    await self._clear_composer_selection(page, composer)
                    await _maybe_await(comp_type_fn(text))
                elif callable(kbd_type_fn):
                    await self._clear_composer_selection(page, composer)
                    await _maybe_await(kbd_type_fn(text))
                actual_retry = await self._read_composer_text(composer, is_contenteditable=True)
                if actual_retry is not None and not self._composer_text_matches(actual_retry, text):
                    raise RuntimeError(
                        "Composer text mismatch after injection: "
                        f"expected={text!r}, actual={actual_retry!r}"
                    )
            return

        if callable(fill_fn):
            await _maybe_await(fill_fn(text))
            return

        if callable(insert_fn):
            await self._clear_composer_selection(page, composer)
            await _maybe_await(insert_fn(text))
            return

        if callable(comp_type_fn):
            await _maybe_await(comp_type_fn(text))
            return

        raise RuntimeError("Composer element does not support fill, keyboard insert, or type.")

    async def _is_button_disabled(self, button: Any) -> bool:
        is_disabled_fn = getattr(button, "is_disabled", None)
        if callable(is_disabled_fn):
            try:
                if bool(await _maybe_await(is_disabled_fn())):
                    return True
            except Exception:
                pass
        get_attr = getattr(button, "get_attribute", None)
        if callable(get_attr):
            try:
                aria_disabled = await _maybe_await(get_attr("aria-disabled"))
                if str(aria_disabled or "").strip().lower() == "true":
                    return True
            except Exception:
                pass
        return False

    async def _submit_prompt(
        self,
        page: Any,
        composer: Any,
        selectors: Mapping[str, Sequence[str]],
    ) -> None:
        send_timeout = min(2000, self.selector_timeout_ms)
        wait_deadline = time.monotonic() + (1.5 if self.poll_interval_sec >= 0.1 else 0.0)
        while True:
            send_btn = await find_first_visible_async(
                page,
                selectors.get("send_button", ()),
                timeout_ms=send_timeout,
            )
            if send_btn is not None and not await self._is_button_disabled(send_btn):
                await _maybe_await(send_btn.click())
                return
            if time.monotonic() >= wait_deadline:
                break
            await asyncio.sleep(min(0.15, max(0.05, wait_deadline - time.monotonic())))

        press_fn = getattr(composer, "press", None)
        if callable(press_fn):
            await _maybe_await(press_fn("Enter"))
            return

        keyboard = getattr(page, "keyboard", None)
        if keyboard is not None and callable(getattr(keyboard, "press", None)):
            await _maybe_await(keyboard.press("Enter"))
            return

        raise RuntimeError("Unable to submit prompt: send button not found and Enter unavailable.")

    async def _capture_candidate_bytes(
        self,
        page: Any,
        candidate: _MediaCandidate,
    ) -> tuple[bytes, str]:
        src = candidate.src
        if src.lower().startswith("data:"):
            return _decode_data_uri(src)

        if src.lower().startswith(("blob:", "https://", "http://")):
            try:
                fetched = await _maybe_await(page.evaluate(_FETCH_MEDIA_AS_BASE64_JS, src))
                if isinstance(fetched, dict) and isinstance(fetched.get("base64"), str):
                    data = base64.b64decode(fetched["base64"])
                    mime = str(fetched.get("mimeType") or "")
                    if data:
                        return data, mime
            except Exception:
                if candidate.media_kind != "image":
                    raise

            # Image canvas fallback when fetch is blocked by CORS/blob lifecycle
            if candidate.media_kind == "image":
                eval_fn = getattr(candidate.locator, "evaluate", None)
                if callable(eval_fn):
                    data_url = await _maybe_await(eval_fn(_IMAGE_ELEMENT_TO_DATA_URL_JS))
                    if isinstance(data_url, str) and data_url.lower().startswith("data:"):
                        return _decode_data_uri(data_url)

        raise RuntimeError(f"Unsupported or unreadable media source: {src[:64]!r}")

    async def _try_download_fallback(
        self,
        page: Any,
        latest_turn: Any,
        selectors: Mapping[str, Sequence[str]],
        mode: str,
        run_dir_name: str,
        next_index: int,
    ) -> Optional[str]:
        expect_download = getattr(page, "expect_download", None)
        if not callable(expect_download):
            return None

        download_selectors = selectors.get("download_button", ())
        download_btn = None
        if latest_turn is not None:
            download_btn = await find_first_visible_async(
                latest_turn,
                download_selectors,
                timeout_ms=0,
            )
        if download_btn is None:
            download_btn = await find_first_visible_async(
                page,
                download_selectors,
                timeout_ms=0,
            )
        if download_btn is None:
            return None

        async with expect_download(timeout=self.download_timeout_ms) as dl_info:
            await _maybe_await(download_btn.click())
        download = await _maybe_await(dl_info.value)

        suggested = str(getattr(download, "suggested_filename", "") or "")
        filename = sanitize_media_filename(
            next_index,
            media_kind="video" if mode == "video" else "image",
            suggested_name=suggested,
        )
        run_dir = resolve_contained_path(self.outputs_dir, run_dir_name)
        run_dir.mkdir(parents=True, exist_ok=True)
        target_path = resolve_contained_path(self.outputs_dir, run_dir_name, filename)

        save_as = getattr(download, "save_as", None)
        if callable(save_as):
            await _maybe_await(save_as(str(target_path)))
            if target_path.exists() and target_path.stat().st_size > 0:
                return str(target_path)

        path_fn = getattr(download, "path", None)
        if callable(path_fn):
            temp_path = await _maybe_await(path_fn())
            if temp_path:
                payload = Path(temp_path).read_bytes()
                if payload:
                    target_path.write_bytes(payload)
                    return str(target_path)

        return None

    def _next_timestamp_dir_name(self) -> str:
        now = datetime.now()
        while True:
            candidate = now.strftime("%Y%m%d_%H%M%S_%f")
            if not (self.outputs_dir / candidate).exists():
                return candidate
            now = now + timedelta(microseconds=1)

    async def _capture_and_persist_media(
        self,
        page: Any,
        latest_turn: Any,
        selectors: Mapping[str, Sequence[str]],
        mode: str,
        baseline_media_keys: set[str],
    ) -> tuple[list[str], list[str]]:
        candidates = await self._collect_media_candidates(
            page,
            latest_turn,
            selectors,
            exclude_keys=baseline_media_keys,
        )
        run_dir_name = self._next_timestamp_dir_name()
        saved_paths: list[str] = []
        capture_errors: list[str] = []

        for candidate in candidates:
            try:
                payload, mime_type = await self._capture_candidate_bytes(page, candidate)
                if not payload:
                    continue
                filename = sanitize_media_filename(
                    len(saved_paths) + 1,
                    media_kind=candidate.media_kind,
                    mime_type=mime_type,
                    data=payload,
                    url=candidate.src,
                )
                run_dir = resolve_contained_path(self.outputs_dir, run_dir_name)
                run_dir.mkdir(parents=True, exist_ok=True)
                target_path = resolve_contained_path(self.outputs_dir, run_dir_name, filename)
                target_path.write_bytes(payload)
                saved_paths.append(str(target_path))
            except Exception as exc:
                capture_errors.append(f"{type(exc).__name__}: {exc}")

        if not saved_paths and mode in {"image", "video"}:
            try:
                downloaded = await self._try_download_fallback(
                    page,
                    latest_turn,
                    selectors,
                    mode,
                    run_dir_name,
                    next_index=1,
                )
                if downloaded:
                    saved_paths.append(downloaded)
            except Exception as exc:
                capture_errors.append(f"Download fallback failed: {type(exc).__name__}: {exc}")

        return saved_paths, capture_errors

    async def dispatch(
        self,
        mode: Mode | BridgeMode | str,
        prompt: str,
        timeout_sec: float = DEFAULT_DISPATCH_TIMEOUT_SEC,
        *,
        new_chat: bool = True,
        chat_url: Optional[str] = None,
        model_preference: str = "fast",
        model_priority: Optional[Sequence[str]] = None,
    ) -> BridgeDispatchResult:
        """Execute a single-flight Gemini Web task with full timings_ms telemetry."""
        dispatch_t0 = time.monotonic()
        timings: dict[str, Any] = {
            "lock_ms": 0,
            "connect_ms": 0,
            "prepare_ms": 0,
            "model_ms": 0,
            "submit_ms": 0,
            "first_token_ms": 0,
            "generate_ms": 0,
            "retries": 0,
            "total_sec": 0.0,
        }

        def _finish(
            *,
            status: str,
            mode_val: str,
            text: str = "",
            media_files: Optional[list[str]] = None,
            error: Optional[str] = None,
            url: str = "",
            model: str = "",
            error_code: str = "",
            message: str = "",
        ) -> BridgeDispatchResult:
            timings["total_sec"] = round(max(0.0, time.monotonic() - dispatch_t0), 3)
            logger.info(
                "dispatch done status=%s mode=%s model=%s total_sec=%.3f timings=%s",
                status,
                mode_val,
                model or "unknown",
                timings["total_sec"],
                timings,
            )
            return BridgeDispatchResult(
                status=status,
                mode=mode_val,
                text=text,
                media_files=media_files or [],
                error=error,
                chat_url=url,
                active_model=model,
                timings_ms=dict(timings),
                error_code=error_code,
                message=message,
            )

        try:
            normalized_mode, cleaned_prompt, validated_timeout, normalized_pref = (
                self._validate_inputs(mode, prompt, timeout_sec, model_preference)
            )
        except ValueError as exc:
            return _finish(
                status=STATUS_ERROR,
                mode_val=_enum_or_str(mode),
                error=str(exc),
            )

        # Fast-reject during freeze cooldown without acquiring lock or touching browser.
        in_cooldown, remaining_sec = self._circuit.check_cooldown()
        if in_cooldown:
            msg = f"网页端刚连续思考卡顿，自动冷却中，请约 {remaining_sec} 秒后重试"
            return _finish(
                status=STATUS_RATE_LIMITED,
                mode_val=normalized_mode,
                error=f"{ERROR_CODE_WEB_COOLDOWN}: {msg}",
                error_code=ERROR_CODE_WEB_COOLDOWN,
                message=msg,
            )

        active_model = ""
        current_chat_url = ""
        file_lock: Optional[CrossProcessFileLock] = (
            CrossProcessFileLock(
                self.lock_path,
                timeout_sec=self.lock_timeout_sec,
                caller=self.lock_caller or f"dispatcher:{normalized_mode}",
            )
            if self.lock_path is not None
            else None
        )

        async with self._lock:
            try:
                t_lock = time.monotonic()
                effective_lock_timeout = (
                    min(self.lock_timeout_sec, max(5.0, validated_timeout * 0.6))
                    if validated_timeout <= 60
                    else self.lock_timeout_sec
                )
                if file_lock is not None:
                    try:
                        await file_lock.acquire_async(timeout_sec=effective_lock_timeout)
                    except TimeoutError as exc:
                        timings["lock_ms"] = int((time.monotonic() - t_lock) * 1000)
                        return _finish(
                            status=STATUS_TIMEOUT,
                            mode_val=normalized_mode,
                            error=str(exc),
                        )
                timings["lock_ms"] = int((time.monotonic() - t_lock) * 1000)

                # 1. Pre-flight health check (never type/submit if human action needed)
                t_conn = time.monotonic()
                health = await self._run_health_check()
                timings["connect_ms"] = int((time.monotonic() - t_conn) * 1000)
                health_status = _enum_or_str(getattr(health, "status", STATUS_NEED_HUMAN_BROWSER))
                if not getattr(health, "ok", False) or health_status != STATUS_OK:
                    reason = (
                        getattr(health, "error", None)
                        or getattr(health, "detail", None)
                        or "Browser health check failed; human action required."
                    )
                    return _finish(
                        status=STATUS_NEED_HUMAN_BROWSER,
                        mode_val=normalized_mode,
                        error=str(reason),
                    )

                # 2. Hot-reload selectors on every dispatch
                try:
                    selectors = self.selector_store.all()
                except SelectorConfigError as exc:
                    return _finish(
                        status=STATUS_ERROR,
                        mode_val=normalized_mode,
                        error=str(exc),
                    )

                page = getattr(self.cdp_client, "page", None)
                if page is None:
                    page = await _maybe_await(self.cdp_client.get_or_create_page())
                if page is None:
                    return _finish(
                        status=STATUS_NEED_HUMAN_BROWSER,
                        mode_val=normalized_mode,
                        error="No active Gemini browser page available.",
                    )

                # 2.5 Activate tab, session isolation / continuation & preferred model check
                t_prep = time.monotonic()
                await bring_page_to_front_async(page)
                await self._prepare_session(
                    page,
                    new_chat=bool(new_chat),
                    chat_url=chat_url,
                    selectors=selectors,
                )
                timings["prepare_ms"] = int((time.monotonic() - t_prep) * 1000)
                current_chat_url = str(getattr(page, "url", "") or "")

                t_model = time.monotonic()
                active_model = await self._ensure_preferred_model(
                    page,
                    normalized_pref,
                    selectors,
                    model_priority=model_priority,
                )
                timings["model_ms"] = int((time.monotonic() - t_model) * 1000)

                response_selectors = selectors.get("assistant_response", ())
                user_query_selectors = selectors.get(
                    "user_query",
                    (
                        "[data-test-id='user-query']",
                        "[data-testid='user-prompt-content']",
                        "user-query",
                    ),
                )
                effective_thinking_blocks = _merge_selectors(
                    selectors.get("thinking_blocks", ()),
                    _BUILTIN_THINKING_BLOCK_SELECTORS,
                )
                effective_thinking_indicators = _merge_selectors(
                    selectors.get("thinking_indicator", ()),
                    _BUILTIN_THINKING_INDICATOR_SELECTORS,
                )
                effective_action_bar_selectors = _merge_selectors(
                    selectors.get("response_action_bar", ()),
                    _BUILTIN_ACTION_BAR_SELECTORS,
                )

                deadline = dispatch_t0 + validated_timeout
                max_attempts = 1 + self.max_frozen_retries
                active_pref = normalized_pref
                active_priority = model_priority
                last_soft_error_msg: Optional[str] = None
                latest_turn: Any = None
                latest_text = ""
                baseline_media_keys: set[str] = set()

                for attempt in range(max_attempts):
                    # 3. Record baseline turn count, latest text, and existing media keys
                    baseline_user_turns = await self._count_user_turns(page, user_query_selectors)
                    baseline_turn_count, baseline_latest_turn = await self._find_assistant_turns(
                        page, response_selectors
                    )
                    baseline_latest_text = await self._extract_turn_markdown(
                        baseline_latest_turn, effective_thinking_blocks
                    )
                    if normalized_mode == "prompt":
                        baseline_media_keys = set()
                    else:
                        baseline_media = await self._collect_media_candidates(
                            page, baseline_latest_turn, selectors
                        )
                        baseline_media_keys = {item.key for item in baseline_media}

                    # 4. Mode activation, prompt fill, submit, and delivery verification
                    t_sub = time.monotonic()
                    effective_prompt = await self._activate_mode_and_build_prompt(
                        page, normalized_mode, cleaned_prompt, selectors
                    )
                    composer = await find_first_visible_async(
                        page,
                        selectors.get("composer_input", ()),
                        timeout_ms=self.selector_timeout_ms,
                    )
                    if composer is None:
                        return _finish(
                            status=STATUS_NEED_HUMAN_BROWSER,
                            mode_val=normalized_mode,
                            error="Gemini composer input was not visible.",
                            url=current_chat_url,
                            model=active_model,
                        )

                    await self._fill_composer(page, composer, effective_prompt)
                    await self._submit_prompt(page, composer, selectors)

                    # Verify prompt actually landed (resubmit once if silently dropped).
                    verify_deadline = time.monotonic() + (
                        1.8 if self.poll_interval_sec >= 0.05 else 0.0
                    )
                    submitted_ok = False
                    while True:
                        u_turns = await self._count_user_turns(page, user_query_selectors)
                        if u_turns > baseline_user_turns:
                            submitted_ok = True
                            break
                        cur_stop = await find_first_visible_async(
                            page, selectors.get("stop_button", ()), timeout_ms=0
                        )
                        cur_think = await find_first_visible_async(
                            page, effective_thinking_indicators, timeout_ms=0
                        )
                        if cur_stop is not None or cur_think is not None:
                            submitted_ok = True
                            break
                        t_cnt, t_latest = await self._find_assistant_turns(page, response_selectors)
                        if t_cnt > baseline_turn_count:
                            submitted_ok = True
                            break
                        if t_latest is not None:
                            t_txt = await self._extract_turn_markdown(
                                t_latest, effective_thinking_blocks
                            )
                            if t_txt and t_txt.strip() != baseline_latest_text.strip():
                                submitted_ok = True
                                break
                        comp_text = await self._read_composer_text(
                            composer, is_contenteditable=True
                        )
                        if comp_text is not None and not self._composer_text_matches(
                            comp_text, effective_prompt
                        ):
                            submitted_ok = True
                            break
                        if time.monotonic() >= verify_deadline:
                            break
                        await asyncio.sleep(0.1)

                    if not submitted_ok:
                        logger.warning(
                            "Submit verification saw no UI transition; retrying submit once (attempt=%d).",
                            attempt + 1,
                        )
                        await self._submit_prompt(page, composer, selectors)
                    t_gen_start = time.monotonic()
                    timings["submit_ms"] = int((t_gen_start - t_sub) * 1000)

                    # 5. Poll until stop button & thinking indicator disappear AND DOM stabilizes
                    seen_new_response = False
                    ever_saw_generating = False
                    max_seen_text_len = 0
                    max_seen_media_count = 0
                    idle_no_content_since: Optional[float] = None
                    last_signature: Optional[tuple[str, tuple[str, ...]]] = None
                    stable_count = 0
                    stable_since: Optional[float] = None
                    thinking_stale_since: Optional[float] = None
                    thinking_stale_sig: Optional[tuple[str, tuple[str, ...]]] = None
                    frozen_since: Optional[float] = None
                    frozen_sig: Optional[tuple[str, str, tuple[str, ...]]] = None
                    last_human_check_at = 0.0
                    soft_err_since: Optional[float] = None
                    first_token_recorded = False
                    latest_turn = None
                    latest_text = ""
                    retrying_attempt = False

                    while True:
                        now_loop = time.monotonic()
                        if last_human_check_at == 0.0 or (now_loop - last_human_check_at) >= 1.0:
                            last_human_check_at = now_loop
                            human_reason = await self._detect_human_intervention(page, selectors)
                            if human_reason is not None:
                                timings["generate_ms"] = int((time.monotonic() - t_gen_start) * 1000)
                                return _finish(
                                    status=STATUS_NEED_HUMAN_BROWSER,
                                    mode_val=normalized_mode,
                                    error=human_reason,
                                    url=str(getattr(page, "url", "") or current_chat_url),
                                    model=clean_model_label(active_model),
                                )

                        stop_btn = await find_first_visible_async(
                            page,
                            selectors.get("stop_button", ()),
                            timeout_ms=0,
                        )
                        if stop_btn is not None and await self._is_button_disabled(stop_btn):
                            stop_btn = None
                        thinking_el = await find_first_visible_async(
                            page,
                            effective_thinking_indicators,
                            timeout_ms=0,
                        )

                        turn_count, latest_turn = await self._find_assistant_turns(
                            page, response_selectors
                        )
                        latest_text = await self._extract_turn_markdown(
                            latest_turn, effective_thinking_blocks
                        )
                        if normalized_mode == "prompt":
                            media_keys: tuple[str, ...] = ()
                        else:
                            new_media = await self._collect_media_candidates(
                                page,
                                latest_turn,
                                selectors,
                                exclude_keys=baseline_media_keys,
                            )
                            media_keys = tuple(sorted(item.key for item in new_media))

                        if turn_count > baseline_turn_count:
                            if latest_text.strip() or media_keys:
                                seen_new_response = True
                        elif (
                            turn_count > 0
                            and turn_count == baseline_turn_count
                            and (
                                (
                                    latest_text.strip()
                                    and latest_text.strip() != baseline_latest_text.strip()
                                )
                                or media_keys
                            )
                        ):
                            seen_new_response = True

                        if seen_new_response and not first_token_recorded:
                            first_token_recorded = True
                            timings["first_token_ms"] = int((time.monotonic() - t_gen_start) * 1000)

                        action_bar_visible = (
                            latest_turn is not None
                            and await find_first_visible_async(
                                latest_turn, effective_action_bar_selectors, timeout_ms=0
                            )
                            is not None
                        )
                        if (
                            stop_btn is not None
                            and thinking_el is None
                            and seen_new_response
                            and action_bar_visible
                        ):
                            is_generating = False
                        else:
                            is_generating = (stop_btn is not None) or (thinking_el is not None)
                        if is_generating:
                            ever_saw_generating = True
                            idle_no_content_since = None

                        cur_text_len = len(latest_text.strip()) if seen_new_response else 0
                        text_grew = (cur_text_len > max_seen_text_len) or (
                            seen_new_response and len(media_keys) > max_seen_media_count
                        )
                        if text_grew:
                            max_seen_text_len = max(max_seen_text_len, cur_text_len)
                            max_seen_media_count = max(max_seen_media_count, len(media_keys))
                            idle_no_content_since = None

                        page_err = await self._detect_page_error(page, selectors)
                        if page_err is not None and not is_generating:
                            timings["generate_ms"] = int((time.monotonic() - t_gen_start) * 1000)
                            return _finish(
                                status=STATUS_ERROR,
                                mode_val=normalized_mode,
                                error=f"Gemini Web page error detected (stalled): {page_err}",
                                url=str(getattr(page, "url", "") or current_chat_url),
                                model=clean_model_label(active_model),
                            )

                        now_mono = time.monotonic()
                        if (
                            seen_new_response
                            and thinking_el is None
                            and normalized_mode == "prompt"
                            and detect_soft_error(latest_text) is not None
                        ):
                            if stop_btn is None:
                                break
                            if soft_err_since is None:
                                soft_err_since = now_mono
                            elif (now_mono - soft_err_since) >= 1.5:
                                with suppress(Exception):
                                    await _maybe_await(stop_btn.click())
                                break
                        else:
                            soft_err_since = None

                        if is_generating:
                            stable_count = 0
                            last_signature = None
                            stable_since = None
                            if (
                                not seen_new_response
                                and self.frozen_thinking_timeout_sec is not None
                            ):
                                raw_turn_text = await self._read_raw_turn_text(latest_turn)
                                activity_sig = (raw_turn_text, latest_text, media_keys)
                                if activity_sig != frozen_sig:
                                    frozen_sig = activity_sig
                                    frozen_since = now_mono
                                else:
                                    eff_frozen_sec = self.frozen_thinking_timeout_sec
                                    if self.poll_interval_sec >= 0.05:
                                        if normalized_mode == "prompt" and validated_timeout <= 45:
                                            eff_frozen_sec = min(self.frozen_thinking_timeout_sec, 12.0)
                                        else:
                                            eff_frozen_sec = min(
                                                self.frozen_thinking_timeout_sec,
                                                max(12.0, validated_timeout * 0.55),
                                            )
                                    if (
                                        frozen_since is not None
                                        and (now_mono - frozen_since) >= eff_frozen_sec
                                    ):
                                        stop_clicked = False
                                        target_stop = stop_btn
                                        if target_stop is None:
                                            target_stop = await find_first_visible_async(
                                                page,
                                                selectors.get("stop_button", ()),
                                                timeout_ms=0,
                                            )
                                        if target_stop is not None:
                                            try:
                                                await _maybe_await(target_stop.click())
                                                stop_clicked = True
                                            except Exception as exc:
                                                logger.warning(
                                                    "Failed to click Stop on frozen thinking (%s: %s).",
                                                    type(exc).__name__,
                                                    exc,
                                                )
                                        min_retry_left = (
                                            self.stop_rest_sec
                                            + (4.0 if self.poll_interval_sec >= 0.05 else 0.02)
                                        )
                                        if (
                                            attempt + 1 < max_attempts
                                            and (deadline - time.monotonic()) > min_retry_left
                                        ):
                                            timings["retries"] += 1
                                            if active_pref != "fast" or "自动" not in active_model.lower():
                                                active_pref = "fast"
                                                active_priority = None
                                            logger.warning(
                                                "Frozen thinking detected after %.1fs (stop_clicked=%s); "
                                                "resting %.2fs then retrying on clean /app chat with pref=%s (%d/%d).",
                                                now_mono - frozen_since,
                                                stop_clicked,
                                                self.stop_rest_sec,
                                                active_pref,
                                                attempt + 2,
                                                max_attempts,
                                            )
                                            if self.stop_rest_sec > 0:
                                                await asyncio.sleep(self.stop_rest_sec)
                                            await bring_page_to_front_async(page)
                                            await self._prepare_session(
                                                page,
                                                new_chat=True,
                                                chat_url=None,
                                                selectors=selectors,
                                                force_reload=True,
                                            )
                                            if self.poll_interval_sec >= 0.05:
                                                await asyncio.sleep(0.3)
                                            current_chat_url = str(
                                                getattr(page, "url", "") or current_chat_url
                                            )
                                            active_model = await self._ensure_preferred_model(
                                                page,
                                                active_pref,
                                                selectors,
                                                model_priority=active_priority,
                                            )
                                            retrying_attempt = True
                                            break
                                        timings["generate_ms"] = int(
                                            (time.monotonic() - t_gen_start) * 1000
                                        )
                                        self._circuit.record_freeze_or_timeout()
                                        return _finish(
                                            status=STATUS_TIMEOUT,
                                            mode_val=normalized_mode,
                                            error=(
                                                f"Frozen thinking aborted after {now_mono - frozen_since:.1f}s "
                                                f"(frozen_thinking=True, stop_clicked={stop_clicked}, "
                                                f"retries={attempt}, seen_response=False, text_len=0, "
                                                f"thinking={thinking_el is not None})."
                                            ),
                                            url=str(getattr(page, "url", "") or current_chat_url),
                                            model=clean_model_label(active_model),
                                        )
                            else:
                                frozen_sig = None
                                frozen_since = None

                            if (
                                stop_btn is None
                                and thinking_el is not None
                                and seen_new_response
                                and self.thinking_stale_grace_sec is not None
                            ):
                                cur_sig = (latest_text, media_keys)
                                if cur_sig != thinking_stale_sig:
                                    thinking_stale_sig = cur_sig
                                    thinking_stale_since = now_mono
                                elif (
                                    thinking_stale_since is not None
                                    and (now_mono - thinking_stale_since)
                                    >= self.thinking_stale_grace_sec
                                ):
                                    logger.info(
                                        "Stale thinking indicator persisted %.1fs after stop button cleared with stable response; completing.",
                                        now_mono - thinking_stale_since,
                                    )
                                    break
                            else:
                                thinking_stale_sig = None
                                thinking_stale_since = None
                        elif seen_new_response:
                            frozen_sig = None
                            frozen_since = None
                            thinking_stale_sig = None
                            thinking_stale_since = None
                            signature = (latest_text, media_keys)
                            if signature == last_signature:
                                stable_count += 1
                                if stable_since is None:
                                    stable_since = now_mono
                            else:
                                last_signature = signature
                                stable_count = 1
                                stable_since = now_mono
                            required_checks = self.stability_checks
                            if (
                                normalized_mode in {"image", "video"}
                                and not media_keys
                                and self.poll_interval_sec >= 0.05
                            ):
                                required_checks = max(
                                    self.stability_checks,
                                    int(min(30.0, validated_timeout * 0.5) / self.poll_interval_sec),
                                )
                            elapsed_stable = now_mono - (stable_since or now_mono)
                            effective_min_stable_sec = (
                                min(self.min_stable_sec, DEFAULT_ACTION_BAR_STABLE_SEC)
                                if (
                                    normalized_mode == "prompt"
                                    and action_bar_visible
                                    and stop_btn is None
                                    and thinking_el is None
                                )
                                else self.min_stable_sec
                            )
                            if (
                                stable_count >= required_checks
                                and elapsed_stable >= effective_min_stable_sec
                            ):
                                break
                        else:
                            frozen_sig = None
                            frozen_since = None
                            if idle_no_content_since is None:
                                idle_no_content_since = now_mono
                            grace = (
                                self.stall_grace_sec
                                if ever_saw_generating
                                else self.no_start_grace_sec
                            )
                            if grace is not None and (now_mono - idle_no_content_since) >= grace:
                                timings["generate_ms"] = int(
                                    (time.monotonic() - t_gen_start) * 1000
                                )
                                return _finish(
                                    status=STATUS_ERROR,
                                    mode_val=normalized_mode,
                                    error=(
                                        last_soft_error_msg
                                        or "Gemini Web generation stalled: stop button absent "
                                        "with no valid response body."
                                    ),
                                    url=str(getattr(page, "url", "") or current_chat_url),
                                    model=clean_model_label(active_model),
                                )

                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            stop_clicked = False
                            target_stop = stop_btn
                            if target_stop is None:
                                target_stop = await find_first_visible_async(
                                    page,
                                    selectors.get("stop_button", ()),
                                    timeout_ms=0,
                                )
                            if target_stop is not None:
                                try:
                                    await _maybe_await(target_stop.click())
                                    stop_clicked = True
                                except Exception as exc:
                                    logger.warning(
                                        "Failed to click Stop button on timeout (%s: %s).",
                                        type(exc).__name__,
                                        exc,
                                    )
                            timings["generate_ms"] = int((time.monotonic() - t_gen_start) * 1000)
                            self._circuit.record_freeze_or_timeout()
                            return _finish(
                                status=STATUS_TIMEOUT,
                                mode_val=normalized_mode,
                                error=(
                                    f"Timed out after {validated_timeout:g}s waiting for "
                                    f"Gemini response (stop_clicked={stop_clicked}, "
                                    f"seen_response={seen_new_response}, "
                                    f"text_len={len(latest_text.strip())}, "
                                    f"thinking={thinking_el is not None})."
                                ),
                                url=str(getattr(page, "url", "") or current_chat_url),
                                model=clean_model_label(active_model),
                            )
                        await asyncio.sleep(min(self.poll_interval_sec, remaining))

                    if retrying_attempt:
                        continue
                    timings["generate_ms"] = int((time.monotonic() - t_gen_start) * 1000)

                    # Auto-retry once on transient soft-error refusal using fast/Auto tier.
                    soft_error_phrase = detect_soft_error(latest_text)
                    min_soft_retry_left = 6.0 if self.poll_interval_sec >= 0.05 else 0.02
                    if (
                        soft_error_phrase is not None
                        and normalized_mode == "prompt"
                        and attempt + 1 < max_attempts
                        and (deadline - time.monotonic()) > min_soft_retry_left
                    ):
                        timings["retries"] += 1
                        last_soft_error_msg = (
                            f"Gemini Web soft error detected ({soft_error_phrase}): "
                            f"{latest_text.strip()}"
                        )
                        active_pref = "fast"
                        active_priority = None
                        logger.warning(
                            "Soft error (%s) detected; retrying on fresh chat with fast/Auto (%d/%d).",
                            soft_error_phrase,
                            attempt + 2,
                            max_attempts,
                        )
                        await bring_page_to_front_async(page)
                        await self._prepare_session(
                            page,
                            new_chat=True,
                            chat_url=None,
                            selectors=selectors,
                            force_reload=True,
                        )
                        if self.poll_interval_sec >= 0.05:
                            await asyncio.sleep(0.25)
                        current_chat_url = str(getattr(page, "url", "") or current_chat_url)
                        active_model = await self._ensure_preferred_model(
                            page,
                            active_pref,
                            selectors,
                            model_priority=active_priority,
                        )
                        continue
                    break

                current_chat_url = str(getattr(page, "url", "") or current_chat_url)

                # 6. Capture and persist any newly generated media safely
                media_files, capture_errors = await self._capture_and_persist_media(
                    page,
                    latest_turn,
                    selectors,
                    normalized_mode,
                    baseline_media_keys,
                )

                if not media_files and capture_errors and normalized_mode in {"image", "video"}:
                    return _finish(
                        status=STATUS_ERROR,
                        mode_val=normalized_mode,
                        text=latest_text,
                        error="; ".join(capture_errors),
                        url=current_chat_url,
                        model=clean_model_label(active_model),
                    )

                cleaned_active_model = clean_model_label(active_model)
                soft_error_phrase = detect_soft_error(latest_text)
                if soft_error_phrase is not None:
                    return _finish(
                        status=STATUS_ERROR,
                        mode_val=normalized_mode,
                        media_files=media_files,
                        error=(
                            f"Gemini Web soft error detected ({soft_error_phrase}): "
                            f"{latest_text.strip()}"
                        ),
                        url=current_chat_url,
                        model=cleaned_active_model,
                    )

                self._circuit.record_success()
                return _finish(
                    status=STATUS_OK,
                    mode_val=normalized_mode,
                    text=latest_text,
                    media_files=media_files,
                    url=current_chat_url,
                    model=cleaned_active_model,
                )

            except Exception as exc:
                return _finish(
                    status=STATUS_ERROR,
                    mode_val=normalized_mode,
                    error=f"{type(exc).__name__}: {exc}",
                    url=current_chat_url,
                    model=active_model,
                )
            finally:
                if file_lock is not None:
                    file_lock.release()
