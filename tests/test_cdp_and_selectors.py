"""Offline unit tests for SelectorStore hot-reload and GeminiCDPClient."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

from gemini_web_bridge.cdp_client import (
    GeminiCDPClient,
    validate_local_cdp_url,
)
from gemini_web_bridge.models import (
    STATUS_NEED_HUMAN_BROWSER,
    STATUS_OK,
)
from gemini_web_bridge.selectors import SelectorConfigError, SelectorStore


class MockLocator:
    """Pure in-memory mock of a Playwright async Locator."""

    def __init__(self, visibility_flags: list[bool], text: str = "") -> None:
        self._visibility_flags = list(visibility_flags)
        self._text = text

    async def count(self) -> int:
        return len(self._visibility_flags)

    def nth(self, index: int) -> "MockLocator":
        return MockLocator([self._visibility_flags[index]], text=self._text)

    async def is_visible(self) -> bool:
        return bool(self._visibility_flags and self._visibility_flags[0])

    async def inner_text(self, timeout: Optional[int] = None) -> str:
        return self._text


class MockPage:
    """Pure in-memory mock of a Playwright async Page."""

    def __init__(
        self,
        url: str = "about:blank",
        *,
        visible_selectors: Optional[dict[str, list[bool] | bool]] = None,
        body_text: str = "",
        goto_redirect_url: Optional[str] = None,
        closed: bool = False,
    ) -> None:
        self.url = url
        self._visible_selectors: dict[str, list[bool]] = {}
        for sel, val in (visible_selectors or {}).items():
            self._visible_selectors[sel] = [val] if isinstance(val, bool) else list(val)
        self._body_text = body_text
        self._goto_redirect_url = goto_redirect_url
        self._closed = closed
        self.goto_calls: list[str] = []
        self.closed_called = False

    def is_closed(self) -> bool:
        return self._closed

    async def goto(
        self,
        url: str,
        *,
        wait_until: Optional[str] = None,
        timeout: Optional[int] = None,
    ) -> None:
        self.goto_calls.append(url)
        self.url = self._goto_redirect_url if self._goto_redirect_url is not None else url

    def locator(self, selector: str) -> MockLocator:
        if selector == "body":
            return MockLocator([True], text=self._body_text)
        flags = self._visible_selectors.get(selector, [])
        return MockLocator(flags)

    async def inner_text(self, selector: str, timeout: Optional[int] = None) -> str:
        if selector == "body":
            return self._body_text
        return ""

    async def close(self) -> None:
        self.closed_called = True
        self._closed = True


class MockContext:
    """Pure in-memory mock of a Playwright async BrowserContext."""

    def __init__(
        self,
        pages: Optional[list[MockPage]] = None,
        *,
        new_page_factory: Optional[Callable[[], MockPage]] = None,
    ) -> None:
        self.pages: list[MockPage] = list(pages or [])
        self._new_page_factory = new_page_factory or (lambda: MockPage("about:blank"))
        self.new_page_calls = 0
        self.close_called = False
        self.cookies_called = False

    async def new_page(self) -> MockPage:
        self.new_page_calls += 1
        page = self._new_page_factory()
        self.pages.append(page)
        return page

    async def close(self) -> None:
        self.close_called = True

    async def cookies(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        self.cookies_called = True
        raise AssertionError("GeminiCDPClient must NEVER read browser cookies")


class MockBrowser:
    """Pure in-memory mock of a Playwright async Browser."""

    def __init__(self, contexts: Optional[list[MockContext]] = None) -> None:
        self.contexts: list[MockContext] = list(contexts or [])
        self.close_calls = 0
        self._connected = True

    def is_connected(self) -> bool:
        return self._connected

    async def new_context(self) -> MockContext:
        ctx = MockContext()
        self.contexts.append(ctx)
        return ctx

    async def close(self) -> None:
        self.close_calls += 1
        self._connected = False


class MockChromium:
    """Pure in-memory mock of Playwright's chromium browser type."""

    def __init__(
        self,
        browser: Optional[MockBrowser] = None,
        *,
        connect_error: Optional[BaseException] = None,
    ) -> None:
        self._browser = browser
        self._connect_error = connect_error
        self.connect_calls: list[str] = []

    async def connect_over_cdp(
        self,
        endpoint_url: str,
        *,
        timeout: Optional[float] = None,
        **kwargs: Any,
    ) -> MockBrowser:
        self.connect_calls.append(endpoint_url)
        if self._connect_error is not None:
            raise self._connect_error
        assert self._browser is not None
        return self._browser


class MockPlaywright:
    """Pure in-memory mock of Playwright instance returned by async_playwright().start()."""

    def __init__(self, chromium: MockChromium) -> None:
        self.chromium = chromium
        self.stop_calls = 0

    async def stop(self) -> None:
        self.stop_calls += 1


class MockAsyncPlaywrightCM:
    """Pure in-memory mock of async_playwright() context manager."""

    def __init__(self, playwright: MockPlaywright) -> None:
        self._playwright = playwright
        self.start_calls = 0

    async def start(self) -> MockPlaywright:
        self.start_calls += 1
        return self._playwright


def _make_playwright_factory(
    browser: Optional[MockBrowser] = None,
    *,
    connect_error: Optional[BaseException] = None,
) -> tuple[Callable[[], MockAsyncPlaywrightCM], MockPlaywright, MockChromium]:
    chromium = MockChromium(browser=browser, connect_error=connect_error)
    pw = MockPlaywright(chromium=chromium)
    cm = MockAsyncPlaywrightCM(pw)
    return (lambda: cm), pw, chromium


# ---------------------------------------------------------------------------
# 1. SelectorStore hot-reload tests
# ---------------------------------------------------------------------------


def test_selector_store_hot_reload_on_file_change(tmp_path: Path) -> None:
    selectors_file = tmp_path / "selectors.json"
    selectors_file.write_text(
        json.dumps({"composer_input": ["#initial-composer"]}),
        encoding="utf-8",
    )

    store = SelectorStore(path=selectors_file)
    assert store.get("composer_input") == ["#initial-composer"]
    # Unspecified keys fall back to built-in defaults
    assert len(store.get("send_button")) > 0

    # Modify file on disk and bump mtime explicitly to avoid filesystem granularity flakes
    old_stat = selectors_file.stat()
    selectors_file.write_text(
        json.dumps(
            {
                "composer_input": ["#updated-composer", "#fallback-composer"],
                "custom_slot": ["[data-test='slot']"],
            }
        ),
        encoding="utf-8",
    )
    new_mtime = old_stat.st_mtime + 5.0
    os.utime(selectors_file, (new_mtime, new_mtime))

    # Same SelectorStore instance hot-reloads without reinstantiation
    assert store.get("composer_input") == ["#updated-composer", "#fallback-composer"]
    assert store.get("custom_slot") == ["[data-test='slot']"]


def test_selector_store_raises_on_invalid_json(tmp_path: Path) -> None:
    selectors_file = tmp_path / "selectors.json"
    selectors_file.write_text("{not valid json", encoding="utf-8")

    store = SelectorStore(path=selectors_file)
    with pytest.raises(SelectorConfigError):
        store.get("composer_input")


# ---------------------------------------------------------------------------
# 2. validate_local_cdp_url SSRF boundary tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        ("http://127.0.0.1:9222", "http://127.0.0.1:9222"),
        ("http://localhost:9222", "http://localhost:9222"),
        ("http://LOCALHOST:9333/", "http://localhost:9333"),
        ("  http://127.0.0.1:1  ", "http://127.0.0.1:1"),
        ("http://127.0.0.1:65535", "http://127.0.0.1:65535"),
    ],
)
def test_validate_local_cdp_url_accepts_valid_local_urls(
    raw_url: str, expected: str
) -> None:
    assert validate_local_cdp_url(raw_url) == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "127.0.0.1:9222",
        "https://127.0.0.1:9222",
        "ws://127.0.0.1:9222",
        "wss://localhost:9222",
        "file:///etc/passwd",
        "ftp://127.0.0.1:9222",
        "http://127.0.0.1",
        "http://localhost",
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
        "http://127.0.0.1:notaport",
        "http://example.com:9222",
        "http://169.254.169.254:80",
        "http://192.168.1.50:9222",
        "http://0.0.0.0:9222",
        "http://[::1]:9222",
        "http://127.0.0.2:9222",
        "http://localhost.evil.com:9222",
        "http://127.0.0.1.nip.io:9222",
        "http://127.0.0.1@evil.com:9222",
        "http://user:pass@127.0.0.1:9222",
        "http://127.0.0.1:9222/json/version",
        "http://127.0.0.1:9222?foo=bar",
        "http://127.0.0.1:9222#section",
    ],
)
def test_validate_local_cdp_url_rejects_invalid_and_remote_urls(bad_url: str) -> None:
    with pytest.raises(ValueError):
        validate_local_cdp_url(bad_url)


def test_client_init_enforces_local_cdp_url() -> None:
    with pytest.raises(ValueError):
        GeminiCDPClient("http://evil.example:9222")


# ---------------------------------------------------------------------------
# 3. GeminiCDPClient tab reuse, new tab creation, and clean close
# ---------------------------------------------------------------------------


def test_client_reuses_existing_gemini_app_tab_preferentially() -> None:
    other_tab = MockPage("https://example.com/")
    gemini_gem_tab = MockPage("https://gemini.google.com/gems")
    gemini_app_tab = MockPage("https://gemini.google.com/app")
    ctx = MockContext(pages=[other_tab, gemini_gem_tab, gemini_app_tab])
    browser = MockBrowser(contexts=[ctx])
    factory, pw, chromium = _make_playwright_factory(browser)

    async def _run() -> None:
        client = GeminiCDPClient("http://127.0.0.1:9222", playwright_factory=factory)
        page = await client.get_or_create_page()
        assert page is gemini_app_tab
        assert ctx.new_page_calls == 0
        assert gemini_app_tab.goto_calls == []
        assert chromium.connect_calls == ["http://127.0.0.1:9222"]
        await client.close()

    asyncio.run(_run())
    assert browser.close_calls == 0
    assert pw.stop_calls == 1
    assert ctx.close_called is False
    assert gemini_app_tab.closed_called is False


def test_client_reuses_existing_gemini_tab_when_no_app_tab() -> None:
    other_tab = MockPage("https://news.ycombinator.com/")
    gemini_tab = MockPage("https://gemini.google.com/gems")
    ctx = MockContext(pages=[other_tab, gemini_tab])
    browser = MockBrowser(contexts=[ctx])
    factory, _, _ = _make_playwright_factory(browser)

    async def _run() -> None:
        client = GeminiCDPClient("http://localhost:9222", playwright_factory=factory)
        page = await client.get_or_create_page()
        assert page is gemini_tab
        assert ctx.new_page_calls == 0
        await client.close()

    asyncio.run(_run())


def test_client_creates_new_tab_and_navigates_when_no_gemini_tab() -> None:
    other_tab = MockPage("https://example.com/")
    created_page = MockPage("about:blank")
    ctx = MockContext(pages=[other_tab], new_page_factory=lambda: created_page)
    browser = MockBrowser(contexts=[ctx])
    factory, _, _ = _make_playwright_factory(browser)

    async def _run() -> None:
        client = GeminiCDPClient("http://127.0.0.1:9222", playwright_factory=factory)
        page = await client.get_or_create_page()
        assert page is created_page
        assert ctx.new_page_calls == 1
        assert created_page.goto_calls == ["https://gemini.google.com/app"]
        assert created_page.url == "https://gemini.google.com/app"
        await client.close()

    asyncio.run(_run())


def test_client_close_is_idempotent_and_preserves_user_tabs() -> None:
    gemini_tab = MockPage("https://gemini.google.com/app")
    ctx = MockContext(pages=[gemini_tab])
    browser = MockBrowser(contexts=[ctx])
    factory, pw, _ = _make_playwright_factory(browser)

    async def _run() -> None:
        client = GeminiCDPClient("http://127.0.0.1:9222", playwright_factory=factory)
        await client.get_or_create_page()
        await client.close()
        await client.close()  # second close should be a safe no-op

    asyncio.run(_run())
    assert browser.close_calls == 0
    assert pw.stop_calls == 1
    assert ctx.close_called is False
    assert gemini_tab.closed_called is False


def test_client_skips_agent_tab_opens_app_and_close_preserves_cdp_browser() -> None:
    agent_tab = MockPage("https://gemini.google.com/agent")
    created_page = MockPage("about:blank")
    ctx = MockContext(pages=[agent_tab], new_page_factory=lambda: created_page)
    browser = MockBrowser(contexts=[ctx])
    factory, pw, _ = _make_playwright_factory(browser)

    async def _run() -> None:
        client = GeminiCDPClient("http://127.0.0.1:9222", playwright_factory=factory)
        page = await client.get_or_create_page()
        assert page is created_page
        assert agent_tab.goto_calls == []
        assert created_page.goto_calls == ["https://gemini.google.com/app"]
        await client.close()

    asyncio.run(_run())
    assert browser.close_calls == 0
    assert pw.stop_calls == 1
    assert ctx.close_called is False
    assert agent_tab.closed_called is False
    assert created_page.closed_called is False


# ---------------------------------------------------------------------------
# 4. check_health() tests (CDP, auth, captcha/rate-limit, composer OK)
# ---------------------------------------------------------------------------


def test_check_health_cdp_unreachable_returns_need_human_browser() -> None:
    factory, pw, _ = _make_playwright_factory(
        connect_error=ConnectionRefusedError("connect ECONNREFUSED 127.0.0.1:9222")
    )

    async def _run() -> None:
        client = GeminiCDPClient("http://127.0.0.1:9222", playwright_factory=factory)
        result = await client.check_health(selector_timeout_ms=0)
        assert result.ok is False
        assert result.status == STATUS_NEED_HUMAN_BROWSER
        assert result.needs_human is True
        assert result.logged_in is False
        assert "start_chrome_debug.ps1" in result.detail
        await client.close()

    asyncio.run(_run())
    # Playwright driver must be cleaned up when connect_over_cdp fails
    assert pw.stop_calls == 1


def test_check_health_accounts_redirect_returns_need_human_browser() -> None:
    redirected_page = MockPage(
        "about:blank",
        goto_redirect_url=(
            "https://accounts.google.com/v3/signin/identifier"
            "?continue=secret_oauth_token"
        ),
    )
    ctx = MockContext(pages=[], new_page_factory=lambda: redirected_page)
    browser = MockBrowser(contexts=[ctx])
    factory, _, _ = _make_playwright_factory(browser)

    async def _run() -> None:
        client = GeminiCDPClient("http://127.0.0.1:9222", playwright_factory=factory)
        result = await client.check_health(selector_timeout_ms=0)
        assert result.ok is False
        assert result.status == STATUS_NEED_HUMAN_BROWSER
        assert result.needs_human is True
        assert result.logged_in is False
        assert "accounts.google.com" in result.page_url
        assert "secret_oauth_token" not in result.page_url
        assert ctx.cookies_called is False
        await client.close()

    asyncio.run(_run())


def test_check_health_visible_sign_in_prompt_returns_need_human_browser() -> None:
    page = MockPage(
        "https://gemini.google.com/app",
        visible_selectors={
            "button:has-text('Sign in')": True,
        },
        body_text="Meet Gemini. Sign in to continue.",
    )
    ctx = MockContext(pages=[page])
    browser = MockBrowser(contexts=[ctx])
    factory, _, _ = _make_playwright_factory(browser)

    async def _run() -> None:
        client = GeminiCDPClient("http://127.0.0.1:9222", playwright_factory=factory)
        result = await client.check_health(selector_timeout_ms=0)
        assert result.ok is False
        assert result.status == STATUS_NEED_HUMAN_BROWSER
        assert result.needs_human is True
        assert result.logged_in is False
        await client.close()

    asyncio.run(_run())


def test_check_health_captcha_dom_element_returns_need_human_browser() -> None:
    page = MockPage(
        "https://gemini.google.com/app",
        visible_selectors={
            "iframe[src*='recaptcha']": True,
            "rich-textarea [contenteditable='true'][role='textbox']": True,
        },
        body_text="Gemini",
    )
    ctx = MockContext(pages=[page])
    browser = MockBrowser(contexts=[ctx])
    factory, _, _ = _make_playwright_factory(browser)

    async def _run() -> None:
        client = GeminiCDPClient("http://127.0.0.1:9222", playwright_factory=factory)
        result = await client.check_health(selector_timeout_ms=0)
        assert result.ok is False
        assert result.status == STATUS_NEED_HUMAN_BROWSER
        assert result.needs_human is True
        await client.close()

    asyncio.run(_run())


@pytest.mark.parametrize(
    "cue_text",
    [
        "Our systems have detected unusual traffic from your computer network.",
        "Please verify you are human to continue.",
        "Too many requests. Rate limit reached, try again later.",
        "请求过于频繁，请完成人机验证后重试。",
    ],
)
def test_check_health_captcha_or_rate_limit_text_returns_need_human_browser(
    cue_text: str,
) -> None:
    page = MockPage(
        "https://gemini.google.com/app",
        visible_selectors={
            "rich-textarea [contenteditable='true'][role='textbox']": True,
        },
        body_text=cue_text,
    )
    ctx = MockContext(pages=[page])
    browser = MockBrowser(contexts=[ctx])
    factory, _, _ = _make_playwright_factory(browser)

    async def _run() -> None:
        client = GeminiCDPClient("http://127.0.0.1:9222", playwright_factory=factory)
        result = await client.check_health(selector_timeout_ms=0)
        assert result.ok is False
        assert result.status == STATUS_NEED_HUMAN_BROWSER
        assert result.needs_human is True
        await client.close()

    asyncio.run(_run())


def test_check_health_ok_when_logged_in_and_composer_visible() -> None:
    page = MockPage(
        "https://gemini.google.com/app",
        visible_selectors={
            "rich-textarea [contenteditable='true'][role='textbox']": [False, True],
        },
        body_text="Hello! Ask Gemini anything.",
    )
    ctx = MockContext(pages=[page])
    browser = MockBrowser(contexts=[ctx])
    factory, _, _ = _make_playwright_factory(browser)

    async def _run() -> None:
        client = GeminiCDPClient("http://127.0.0.1:9222", playwright_factory=factory)
        result = await client.check_health(selector_timeout_ms=0)
        assert result.ok is True
        assert result.status == STATUS_OK
        assert result.logged_in is True
        assert result.needs_human is False
        assert result.error is None
        assert result.page_url == "https://gemini.google.com/app"
        assert ctx.cookies_called is False
        await client.close()

    asyncio.run(_run())


def test_check_health_picks_up_hot_reloaded_composer_selector(tmp_path: Path) -> None:
    selectors_file = tmp_path / "selectors.json"
    selectors_file.write_text(
        json.dumps({"composer_input": ["#old-composer"]}),
        encoding="utf-8",
    )
    store = SelectorStore(path=selectors_file)

    page = MockPage(
        "https://gemini.google.com/app",
        visible_selectors={"#new-live-composer": True},
        body_text="Ask Gemini",
    )
    ctx = MockContext(pages=[page])
    browser = MockBrowser(contexts=[ctx])
    factory, _, _ = _make_playwright_factory(browser)

    async def _run() -> None:
        client = GeminiCDPClient(
            "http://127.0.0.1:9222",
            selector_store=store,
            playwright_factory=factory,
        )
        before = await client.check_health(selector_timeout_ms=0)
        assert before.ok is False
        assert before.status == STATUS_NEED_HUMAN_BROWSER

        old_stat = selectors_file.stat()
        selectors_file.write_text(
            json.dumps({"composer_input": ["#new-live-composer"]}),
            encoding="utf-8",
        )
        new_mtime = old_stat.st_mtime + 5.0
        os.utime(selectors_file, (new_mtime, new_mtime))

        after = await client.check_health(selector_timeout_ms=0)
        assert after.ok is True
        assert after.status == STATUS_OK
        assert after.logged_in is True
        await client.close()

    asyncio.run(_run())
