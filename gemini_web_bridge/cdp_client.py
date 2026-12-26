"""Async Playwright CDP client and read-only health checks for Gemini Web Bridge."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import inspect
from pathlib import Path
import re
import time
from typing import Any, Callable, Optional, Sequence
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

from .models import (
    BridgeConfig,
    DEFAULT_CDP_URL,
    DEFAULT_GEMINI_URL,
    DEFAULT_SELECTORS_PATH,
    HealthResult,
    STATUS_NEED_HUMAN_BROWSER,
    STATUS_OK,
)
from .selectors import SelectorStore

_ALLOWED_LOCAL_CDP_HOSTS = frozenset({"127.0.0.1", "localhost"})
_MULTI_ACCOUNT_APP_PATH_RE = re.compile(r"^/u/\d+/app(?:/|$)")
_CAPTCHA_OR_RATE_LIMIT_RE = re.compile(
    r"("
    r"\bcaptcha\b|"
    r"\brecaptcha\b|"
    r"verify you are human|"
    r"human verification|"
    r"verify it'?s you|"
    r"i'?m not a robot|"
    r"unusual traffic|"
    r"automated queries|"
    r"suspicious activity|"
    r"too many requests|"
    r"rate limit(?:ed| exceeded)?|"
    r"quota exceeded|"
    r"limit reached|"
    r"try again later|"
    r"人机验证|"
    r"安全验证|"
    r"验证码|"
    r"异常流量|"
    r"请求过于频繁|"
    r"达到上限"
    r")",
    re.IGNORECASE,
)


def validate_local_cdp_url(cdp_url: str) -> str:
    """Validate and normalize a local Chrome CDP URL.

    Enforces an explicit SSRF boundary: only ``http://127.0.0.1:<port>`` or
    ``http://localhost:<port>`` (with optional trailing ``/``) are allowed.
    """
    if not isinstance(cdp_url, str):
        raise ValueError("CDP URL must be a string.")

    cleaned = cdp_url.strip()
    if not cleaned:
        raise ValueError("CDP URL must not be empty.")
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"CDP URL contains invalid whitespace or control characters: {cdp_url!r}")

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme != "http":
        raise ValueError(
            f"CDP URL must use the 'http' scheme (got {parsed.scheme!r}): {cdp_url!r}"
        )

    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"CDP URL must not include user credentials: {cdp_url!r}")

    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_LOCAL_CDP_HOSTS:
        raise ValueError(
            "CDP URL host must be '127.0.0.1' or 'localhost' "
            f"(got {parsed.hostname!r}): {cdp_url!r}"
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"CDP URL has an invalid port: {cdp_url!r}") from exc

    if port is None or port < 1 or port > 65535:
        raise ValueError(
            f"CDP URL must include an explicit port between 1 and 65535: {cdp_url!r}"
        )

    if parsed.netloc.lower() != f"{host}:{port}":
        raise ValueError(f"CDP URL netloc must be exactly '{host}:{port}': {cdp_url!r}")

    if parsed.path not in ("", "/"):
        raise ValueError(f"CDP URL must not include a path component: {cdp_url!r}")

    if parsed.query or parsed.fragment:
        raise ValueError(f"CDP URL must not include query or fragment parameters: {cdp_url!r}")

    return f"http://{host}:{port}"


def _sanitize_url(url: str) -> str:
    """Strip userinfo, query parameters, and fragments from a URL before returning/logging."""
    if not isinstance(url, str) or not url:
        return ""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    if not parsed.scheme:
        return ""
    if not parsed.hostname:
        return f"{parsed.scheme}:{parsed.path}"
    host = parsed.hostname
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    return f"{parsed.scheme}://{netloc}{parsed.path}"


def _gemini_tab_priority(url: str) -> int:
    """Return tab match priority for https://gemini.google.com (higher is preferred)."""
    if not isinstance(url, str) or not url:
        return 0
    try:
        parsed = urlsplit(url)
    except ValueError:
        return 0
    if parsed.scheme.lower() != "https":
        return 0
    if (parsed.hostname or "").lower() != "gemini.google.com":
        return 0
    path = parsed.path or ""
    if path == "/agent" or path.startswith("/agent/"):
        return 0
    if path == "/app" or path.startswith("/app/"):
        return 3
    if _MULTI_ACCOUNT_APP_PATH_RE.match(path):
        return 2
    return 1


def _is_accounts_redirect_url(url: str) -> bool:
    """Return True when the URL points to Google's authentication domain."""
    if not isinstance(url, str) or not url:
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return host == "accounts.google.com" or host.endswith(".accounts.google.com")


def _is_google_sorry_url(url: str) -> bool:
    """Return True when redirected to Google's /sorry unusual-traffic challenge page."""
    if not isinstance(url, str) or not url:
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    return (host == "google.com" or host.endswith(".google.com")) and path.startswith("/sorry")


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


_TRANSPORT_DEAD_RE = re.compile(
    r"target page, context or browser has been closed|target closed|"
    r"connection closed|browser has been closed|event loop is closed|broken pipe",
    re.IGNORECASE,
)


def _is_transport_dead_error(exc: BaseException) -> bool:
    return bool(_TRANSPORT_DEAD_RE.search(f"{type(exc).__name__}: {exc}"))


def _is_page_closed(page: Any) -> bool:
    is_closed_fn = getattr(page, "is_closed", None)
    if callable(is_closed_fn):
        try:
            return bool(is_closed_fn())
        except Exception:
            return True
    return False


async def _probe_visible_locator_async(page: Any, selector: str) -> Any:
    """Return the first visible async Playwright Locator matching selector, or None."""
    try:
        locator = page.locator(selector)
        count = await _maybe_await(locator.count())
    except Exception:
        return None

    if not isinstance(count, int) or count <= 0:
        return None

    for idx in range(count):
        candidate = locator.nth(idx)
        try:
            if await _maybe_await(candidate.is_visible()):
                return candidate
        except Exception:
            continue
    return None


async def find_first_visible_async(
    page: Any,
    selectors: Sequence[str],
    timeout_ms: int = 5000,
    poll_interval_ms: int = 100,
) -> Any:
    """Resolve the first visible element across prioritized selectors asynchronously."""
    candidates = [sel for sel in selectors if isinstance(sel, str) and sel.strip()]
    if not candidates:
        return None

    timeout_sec = max(0.0, timeout_ms / 1000.0)
    poll_sec = max(0.01, poll_interval_ms / 1000.0)
    deadline = time.monotonic() + timeout_sec

    while True:
        for selector in candidates:
            matched = await _probe_visible_locator_async(page, selector)
            if matched is not None:
                return matched

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        await asyncio.sleep(min(poll_sec, remaining))


async def bring_page_to_front_async(page: Any) -> bool:
    """Safely activate the target tab to avoid Chromium background rendering throttling."""
    bring_fn = getattr(page, "bring_to_front", None)
    if not callable(bring_fn):
        return False
    try:
        await _maybe_await(bring_fn())
        return True
    except Exception:
        return False


_READ_NON_CHAT_TEXT_JS = """
() => {
  if (!document || !document.body) return '';
  const clone = document.body.cloneNode(true);
  const drop = [
    'model-response',
    'user-query',
    "[data-test-id='model-response']",
    "[data-test-id='user-query']",
    '[data-message-author-role]',
    'message-content',
    'code',
    'pre',
    'nav',
    "[role='navigation']",
    'mat-sidenav',
  ];
  for (const sel of drop) {
    try {
      clone.querySelectorAll(sel).forEach((el) => el.remove());
    } catch (e) {}
  }
  return clone.innerText || '';
}
"""


async def _read_page_text_async(page: Any, timeout_ms: int = 1000) -> str:
    """Read visible non-chat chrome text from a page without touching cookies or credentials."""
    eval_fn = getattr(page, "evaluate", None)
    if callable(eval_fn):
        try:
            text = await _maybe_await(eval_fn(_READ_NON_CHAT_TEXT_JS))
            if isinstance(text, str) and text.strip():
                return text
        except Exception:
            pass

    inner_text_fn = getattr(page, "inner_text", None)
    if callable(inner_text_fn):
        try:
            text = await _maybe_await(inner_text_fn("body", timeout=timeout_ms))
            if isinstance(text, str):
                return text
        except TypeError:
            try:
                text = await _maybe_await(inner_text_fn("body"))
                if isinstance(text, str):
                    return text
            except Exception:
                pass
        except Exception:
            pass

    locator_fn = getattr(page, "locator", None)
    if callable(locator_fn):
        try:
            body_loc = locator_fn("body")
            body_inner_text = getattr(body_loc, "inner_text", None)
            if callable(body_inner_text):
                try:
                    text = await _maybe_await(body_inner_text(timeout=timeout_ms))
                except TypeError:
                    text = await _maybe_await(body_inner_text())
                if isinstance(text, str):
                    return text
        except Exception:
            pass

    return ""


async def _probe_cdp_port_async(
    host: str,
    port: int,
    timeout_sec: float = 1.0,
) -> tuple[bool, str]:
    """Perform a non-destructive TCP port probe against local CDP endpoint."""
    writer: Any = None
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=max(0.05, float(timeout_sec)),
        )
        return (True, "")
    except (OSError, asyncio.TimeoutError) as exc:
        return (False, f"{type(exc).__name__}: {exc}")
    finally:
        if writer is not None:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
            except Exception:
                pass


class GeminiCDPClient:
    """Manages an async Playwright CDP connection to a user-started local Chrome instance."""

    def __init__(
        self,
        cdp_url: Optional[str] = None,
        *,
        config: Optional[BridgeConfig] = None,
        gemini_url: Optional[str] = None,
        selector_store: Optional[SelectorStore] = None,
        selectors_path: Optional[Path | str] = None,
        connect_timeout_ms: int = 10_000,
        navigation_timeout_ms: int = 30_000,
        connect_retries: int = 2,
        connect_backoff_sec: float = 0.25,
        connect_backoff_max_sec: float = 2.0,
        fast_probe_timeout_sec: float = 1.0,
        enable_fast_probe: Optional[bool] = None,
        playwright_factory: Optional[Callable[[], Any]] = None,
    ) -> None:
        raw_cdp_url = cdp_url if cdp_url is not None else (
            config.cdp_url if config is not None else DEFAULT_CDP_URL
        )
        self.cdp_url: str = validate_local_cdp_url(raw_cdp_url)
        self.gemini_url: str = (
            gemini_url
            if gemini_url is not None
            else (config.gemini_url if config is not None else DEFAULT_GEMINI_URL)
        )
        if selector_store is not None:
            self.selector_store: SelectorStore = selector_store
        else:
            resolved_selectors_path = (
                selectors_path
                if selectors_path is not None
                else (config.selectors_path if config is not None else DEFAULT_SELECTORS_PATH)
            )
            self.selector_store = SelectorStore(path=resolved_selectors_path)

        self.connect_timeout_ms: int = int(connect_timeout_ms)
        self.navigation_timeout_ms: int = int(navigation_timeout_ms)
        self.connect_retries: int = max(0, int(connect_retries))
        self.connect_backoff_sec: float = max(0.0, float(connect_backoff_sec))
        self.connect_backoff_max_sec: float = max(self.connect_backoff_sec, float(connect_backoff_max_sec))
        self.fast_probe_timeout_sec: float = max(0.05, float(fast_probe_timeout_sec))
        self._enable_fast_probe: bool = (
            (playwright_factory is None)
            if enable_fast_probe is None
            else bool(enable_fast_probe)
        )
        self._playwright_factory = playwright_factory

        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None

    @property
    def browser(self) -> Any:
        return self._browser

    @property
    def context(self) -> Any:
        return self._context

    @property
    def page(self) -> Any:
        return self._page

    @property
    def is_connected(self) -> bool:
        if self._browser is None:
            return False
        is_connected_fn = getattr(self._browser, "is_connected", None)
        if callable(is_connected_fn):
            try:
                return bool(is_connected_fn())
            except Exception:
                return False
        return True

    async def __aenter__(self) -> "GeminiCDPClient":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def connect(self) -> Any:
        """Connect Playwright to the local Chrome instance over CDP with fast-probe and backoff."""
        self.cdp_url = validate_local_cdp_url(self.cdp_url)

        if self._browser is not None:
            if self.is_connected:
                return self._browser
            await self.close()

        if self._enable_fast_probe:
            parsed = urlsplit(self.cdp_url)
            host = parsed.hostname or "127.0.0.1"
            port = parsed.port or 9222
            last_probe_err = ""
            max_probe_attempts = max(1, self.connect_retries + 1)
            for attempt in range(max_probe_attempts):
                ok, err = await _probe_cdp_port_async(
                    host,
                    port,
                    timeout_sec=self.fast_probe_timeout_sec,
                )
                if ok:
                    last_probe_err = ""
                    break
                last_probe_err = err
                # Fail fast on refused local port after at most 1 brief retry.
                if "ConnectionRefusedError" in err and attempt >= 1:
                    break
                if attempt + 1 < max_probe_attempts and self.connect_backoff_sec > 0:
                    delay = min(
                        self.connect_backoff_max_sec,
                        self.connect_backoff_sec * (2 ** attempt),
                    )
                    await asyncio.sleep(delay)
            if last_probe_err:
                raise ConnectionError(
                    f"CDP port unreachable at {self.cdp_url}: {last_probe_err}"
                )

        factory = self._playwright_factory or async_playwright
        last_exc: Optional[Exception] = None
        max_attempts = max(1, self.connect_retries + 1)
        for attempt in range(max_attempts):
            playwright_cm = factory()
            playwright_instance = await _maybe_await(playwright_cm.start())
            try:
                browser = await _maybe_await(
                    playwright_instance.chromium.connect_over_cdp(
                        self.cdp_url,
                        timeout=self.connect_timeout_ms,
                    )
                )
                self._playwright = playwright_instance
                self._browser = browser
                return browser
            except Exception as exc:
                last_exc = exc
                with suppress(Exception):
                    await _maybe_await(playwright_instance.stop())
                if isinstance(exc, ConnectionRefusedError):
                    break
                if attempt + 1 < max_attempts and self.connect_backoff_sec > 0:
                    delay = min(
                        self.connect_backoff_max_sec,
                        self.connect_backoff_sec * (2 ** attempt),
                    )
                    await asyncio.sleep(delay)
        assert last_exc is not None
        raise last_exc

    def _find_existing_gemini_tab(self, browser: Any) -> tuple[Any, Any]:
        """Locate the best existing open Gemini tab across browser contexts."""
        best_priority = 0
        best_context: Any = None
        best_page: Any = None

        contexts = list(getattr(browser, "contexts", []) or [])
        for ctx in contexts:
            pages = list(getattr(ctx, "pages", []) or [])
            for page in pages:
                if _is_page_closed(page):
                    continue
                priority = _gemini_tab_priority(getattr(page, "url", "") or "")
                if priority > best_priority:
                    best_priority = priority
                    best_context = ctx
                    best_page = page

        return best_context, best_page

    async def get_or_create_page(self) -> Any:
        """Reuse an open Gemini tab (preferring /app) or open a new tab to Gemini /app."""
        browser = await self.connect()

        matched_ctx, matched_page = self._find_existing_gemini_tab(browser)
        if matched_page is not None:
            self._context = matched_ctx
            self._page = matched_page
            return matched_page

        if self._page is not None and not _is_page_closed(self._page):
            return self._page

        contexts = list(getattr(browser, "contexts", []) or [])
        if contexts:
            context = contexts[0]
        else:
            context = await _maybe_await(browser.new_context())

        page = await _maybe_await(context.new_page())
        self._context = context
        self._page = page
        await _maybe_await(
            page.goto(
                self.gemini_url,
                wait_until="domcontentloaded",
                timeout=self.navigation_timeout_ms,
            )
        )
        return page

    async def check_health(self, selector_timeout_ms: int = 2500) -> HealthResult:
        """Run read-only CDP, authentication, captcha/rate-limit, and composer checks."""
        # (a) CDP connectivity and Gemini tab acquisition
        try:
            await self.connect()
        except Exception as exc:
            return HealthResult(
                ok=False,
                status=STATUS_NEED_HUMAN_BROWSER,
                cdp_url=self.cdp_url,
                page_url="",
                logged_in=False,
                needs_human=True,
                detail=(
                    f"Unable to connect to Chrome CDP at {self.cdp_url}. "
                    "Run gemini_web_bridge/start_chrome_debug.ps1 to start Chrome with "
                    "remote debugging enabled and sign in to Gemini."
                ),
                error=f"{type(exc).__name__}: {exc}",
            )

        try:
            page = await self.get_or_create_page()
        except Exception as exc:
            current_url = _sanitize_url(getattr(self._page, "url", "") or "")
            return HealthResult(
                ok=False,
                status=STATUS_NEED_HUMAN_BROWSER,
                cdp_url=self.cdp_url,
                page_url=current_url,
                logged_in=False,
                needs_human=True,
                detail=(
                    "Connected to Chrome CDP but failed to open or load Gemini Web. "
                    "Inspect the debug Chrome window or restart it via start_chrome_debug.ps1."
                ),
                error=f"{type(exc).__name__}: {exc}",
            )

        raw_url = getattr(page, "url", "") or ""
        safe_url = _sanitize_url(raw_url)

        # (b) URL redirect to accounts.google.com or visible sign-in prompt
        if _is_accounts_redirect_url(raw_url):
            return HealthResult(
                ok=False,
                status=STATUS_NEED_HUMAN_BROWSER,
                cdp_url=self.cdp_url,
                page_url=safe_url,
                logged_in=False,
                needs_human=True,
                detail=(
                    "Gemini redirected to Google sign-in (accounts.google.com). "
                    "Complete login manually in the debug Chrome window."
                ),
                error="Redirected to accounts.google.com",
            )

        login_selectors = self.selector_store.get("login_prompt")
        if await find_first_visible_async(page, login_selectors, timeout_ms=0) is not None:
            return HealthResult(
                ok=False,
                status=STATUS_NEED_HUMAN_BROWSER,
                cdp_url=self.cdp_url,
                page_url=safe_url,
                logged_in=False,
                needs_human=True,
                detail=(
                    "Sign-in prompt detected on Gemini Web. "
                    "Complete login manually in the debug Chrome window."
                ),
                error="Visible sign-in prompt detected",
            )

        # (c) Captcha / human verification / unusual traffic / rate-limit circuit breaker
        if _is_google_sorry_url(raw_url):
            return HealthResult(
                ok=False,
                status=STATUS_NEED_HUMAN_BROWSER,
                cdp_url=self.cdp_url,
                page_url=safe_url,
                logged_in=False,
                needs_human=True,
                detail=(
                    "Google unusual-traffic verification page detected. "
                    "Complete verification manually in the debug Chrome window."
                ),
                error="Google /sorry verification challenge detected",
            )

        captcha_selectors = self.selector_store.get("captcha_or_rate_limit")
        if await find_first_visible_async(page, captcha_selectors, timeout_ms=0) is not None:
            return HealthResult(
                ok=False,
                status=STATUS_NEED_HUMAN_BROWSER,
                cdp_url=self.cdp_url,
                page_url=safe_url,
                logged_in=False,
                needs_human=True,
                detail=(
                    "Captcha, human verification, or rate-limit element detected in DOM. "
                    "Resolve it manually in the debug Chrome window."
                ),
                error="Captcha or rate-limit DOM cue detected",
            )

        page_text = await _read_page_text_async(page)
        if page_text and _CAPTCHA_OR_RATE_LIMIT_RE.search(page_text) is not None:
            return HealthResult(
                ok=False,
                status=STATUS_NEED_HUMAN_BROWSER,
                cdp_url=self.cdp_url,
                page_url=safe_url,
                logged_in=False,
                needs_human=True,
                detail=(
                    "Captcha, human verification, unusual traffic, or rate-limit message "
                    "detected on page. Resolve it manually in the debug Chrome window."
                ),
                error="Captcha or rate-limit text cue detected",
            )

        # (d) Composer input availability via hot-reloaded SelectorStore selectors
        composer_selectors = self.selector_store.get("composer_input")
        composer = await find_first_visible_async(
            page,
            composer_selectors,
            timeout_ms=selector_timeout_ms,
        )
        if composer is None:
            eval_fn = getattr(page, "evaluate", None)
            if callable(eval_fn):
                try:
                    await _maybe_await(eval_fn("1"))
                except Exception as exc:
                    if _is_transport_dead_error(exc):
                        return HealthResult(
                            ok=False,
                            status=STATUS_NEED_HUMAN_BROWSER,
                            cdp_url=self.cdp_url,
                            page_url=safe_url,
                            logged_in=False,
                            needs_human=True,
                            detail="CDP connection closed while checking composer.",
                            error=f"{type(exc).__name__}: {exc}",
                        )
            return HealthResult(
                ok=False,
                status=STATUS_NEED_HUMAN_BROWSER,
                cdp_url=self.cdp_url,
                page_url=safe_url,
                logged_in=False,
                needs_human=True,
                detail=(
                    "Gemini composer input was not visible. "
                    "Ensure the debug Chrome tab is signed in and open at "
                    "https://gemini.google.com/app."
                ),
                error="Composer input not visible",
            )

        return HealthResult(
            ok=True,
            status=STATUS_OK,
            cdp_url=self.cdp_url,
            page_url=safe_url,
            logged_in=True,
            needs_human=False,
            detail="Connected to Chrome CDP with authenticated Gemini composer ready.",
            error=None,
        )

    async def close(self) -> None:
        """Detach Playwright cleanly without closing external CDP browser, contexts, or tabs."""
        playwright_instance = self._playwright
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None

        # Never call page.close(), context.close(), or browser.close() on a
        # connect_over_cdp() handle; stopping Playwright detaches the CDP client
        # while leaving the external Chrome process and port 9222 alive.
        if playwright_instance is not None:
            with suppress(Exception):
                await _maybe_await(playwright_instance.stop())
