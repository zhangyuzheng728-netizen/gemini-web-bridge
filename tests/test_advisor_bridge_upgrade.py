"""Offline unit tests for cross-process locking, session isolation, model switching, and thinking stability."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

import pytest

from gemini_web_bridge.dispatcher import (
    BridgeDispatchResult,
    CrossProcessFileLock,
    DEFAULT_GEMINI_APP_URL,
    GeminiDispatcher,
    clean_model_label,
    detect_soft_error,
)
from gemini_web_bridge.models import HealthResult, STATUS_ERROR, STATUS_OK, STATUS_TIMEOUT
from gemini_web_bridge.selectors import SelectorStore

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_PATH = REPO_ROOT / "gemini_web_bridge" / "cli.py"


class _FakeElement:
    def __init__(
        self,
        *,
        visible: bool = True,
        text: str = "",
        html: str = "",
        on_click: Any = None,
    ) -> None:
        self._visible = visible
        self._text = text
        self._html = html
        self._on_click = on_click
        self.filled: list[str] = []
        self.clicks = 0

    @property
    def first(self) -> "_FakeElement":
        return self

    async def count(self) -> int:
        return 1 if self._visible else 0

    def nth(self, idx: int) -> "_FakeElement":
        return self

    async def is_visible(self) -> bool:
        return self._visible

    async def wait_for(self, state: str = "visible", timeout: int = 0) -> None:
        if not self._visible:
            raise TimeoutError("not visible")

    async def click(self) -> None:
        self.clicks += 1
        if callable(self._on_click):
            self._on_click()

    async def fill(self, text: str) -> None:
        self.filled.append(text)

    async def press(self, key: str) -> None:
        return None

    async def inner_text(self) -> str:
        return self._text

    async def text_content(self) -> str:
        return self._text

    async def inner_html(self) -> str:
        return self._html

    async def get_attribute(self, name: str) -> Optional[str]:
        return None

    async def is_disabled(self) -> bool:
        return False


class _FakeListLocator:
    def __init__(self, items: list[_FakeElement]) -> None:
        self._items = items

    @property
    def first(self) -> _FakeElement:
        return self._items[0] if self._items else _FakeElement(visible=False)

    async def count(self) -> int:
        return len(self._items)

    def nth(self, idx: int) -> _FakeElement:
        return self._items[idx]

    async def is_visible(self) -> bool:
        return bool(self._items and self._items[0]._visible)

    async def wait_for(self, state: str = "visible", timeout: int = 0) -> None:
        if not (self._items and self._items[0]._visible):
            raise TimeoutError("not visible")


class _FakePage:
    def __init__(
        self,
        *,
        url: Optional[str] = None,
        model_label: str = "2.5 Flash",
        model_options: Optional[list[str]] = None,
        thinking_polls: int = 0,
        response_html: str = "<model-thoughts><p>secret scratchpad</p></model-thoughts><p>Final Answer 7391</p>",
    ) -> None:
        self.url = url if url is not None else f"{DEFAULT_GEMINI_APP_URL}/existing123"
        self.goto_calls: list[str] = []
        self.model_label = model_label
        self.model_options = model_options if model_options is not None else ["2.5 Flash", "2.5 Pro"]
        self.menu_open = False
        self.thinking_polls_remaining = thinking_polls
        self.response_html = response_html
        self.submitted = False
        self.composer = _FakeElement(visible=True)
        self.send_btn = _FakeElement(visible=True, on_click=self._on_send)

    def _on_send(self) -> None:
        self.submitted = True
        if self.url.rstrip("/") == DEFAULT_GEMINI_APP_URL:
            self.url = f"{DEFAULT_GEMINI_APP_URL}/newchat999"

    async def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
        self.goto_calls.append(url)
        self.url = url

    async def evaluate(self, script: str, *args: Any) -> Any:
        return ""

    def locator(self, selector: str) -> Any:
        if selector == "composer":
            return self.composer
        if selector == "send":
            return self.send_btn
        if selector == "stop":
            return _FakeElement(visible=False)
        if selector == "thinking":
            if self.submitted and self.thinking_polls_remaining > 0:
                self.thinking_polls_remaining -= 1
                return _FakeElement(visible=True)
            return _FakeElement(visible=False)
        if selector == "model_trigger":
            if not self.model_label:
                return _FakeElement(visible=False)
            return _FakeElement(
                visible=True,
                text=self.model_label,
                on_click=lambda: setattr(self, "menu_open", True),
            )
        if selector == "model_option":
            if not self.menu_open:
                return _FakeListLocator([])
            items = []
            for opt in self.model_options:
                def _select(val: str = opt) -> None:
                    self.model_label = val
                    self.menu_open = False
                items.append(_FakeElement(visible=True, text=opt, on_click=_select))
            return _FakeListLocator(items)
        if selector == "response":
            if not self.submitted:
                return _FakeListLocator([])
            return _FakeListLocator([_FakeElement(visible=True, html=self.response_html)])
        return _FakeListLocator([])


class _FakeCDPClient:
    def __init__(self, page: _FakePage) -> None:
        self.page = page

    async def check_health(self, **kwargs: Any) -> HealthResult:
        return HealthResult(
            ok=True,
            status=STATUS_OK,
            cdp_url="http://127.0.0.1:9222",
            page_url=self.page.url,
            logged_in=True,
            error=None,
        )


def _write_test_selectors(tmp_path: Path) -> SelectorStore:
    sel_path = tmp_path / "selectors.json"
    sel_path.write_text(
        json.dumps(
            {
                "composer_input": ["composer"],
                "send_button": ["send"],
                "stop_button": ["stop"],
                "assistant_response": ["response"],
                "image_tool_trigger": ["img_btn"],
                "video_tool_trigger": ["vid_btn"],
                "generated_images": ["gen_img"],
                "generated_videos": ["gen_vid"],
                "download_button": ["dl_btn"],
                "login_prompt": ["login"],
                "captcha_or_rate_limit": ["captcha"],
                "model_switcher_trigger": ["model_trigger"],
                "model_option_items": ["model_option"],
                "model_tier_keywords": ["Pro", "Thinking", "Advanced", "Neon"],
                "thinking_indicator": ["thinking"],
                "thinking_blocks": ["model-thoughts"],
            }
        ),
        encoding="utf-8",
    )
    return SelectorStore(path=sel_path)


def test_cross_process_file_lock_blocks_and_releases(tmp_path: Path) -> None:
    lock_file = tmp_path / ".bridge.lock"
    lock1 = CrossProcessFileLock(lock_file, timeout_sec=1.0, poll_interval_sec=0.05)
    lock2 = CrossProcessFileLock(lock_file, timeout_sec=0.15, poll_interval_sec=0.05)

    lock1.acquire()
    try:
        with pytest.raises(TimeoutError):
            lock2.acquire()
    finally:
        lock1.release()

    lock2.acquire()
    lock2.release()


def test_session_isolation_new_chat_vs_keep_chat_and_chat_url(tmp_path: Path) -> None:
    store = _write_test_selectors(tmp_path)

    page1 = _FakePage(url=f"{DEFAULT_GEMINI_APP_URL}/old_session")
    dispatcher1 = GeminiDispatcher(
        _FakeCDPClient(page1),
        selector_store=store,
        outputs_dir=tmp_path / "out1",
        poll_interval_sec=0.01,
        lock_path=tmp_path / "lock1",
    )
    res1 = asyncio.run(dispatcher1.dispatch("prompt", "hello", new_chat=True))
    assert isinstance(res1, BridgeDispatchResult)
    assert res1.status == STATUS_OK
    assert page1.goto_calls == [DEFAULT_GEMINI_APP_URL]
    assert res1.chat_url == f"{DEFAULT_GEMINI_APP_URL}/newchat999"

    page2 = _FakePage(url=DEFAULT_GEMINI_APP_URL)
    dispatcher2 = GeminiDispatcher(
        _FakeCDPClient(page2),
        selector_store=store,
        outputs_dir=tmp_path / "out2",
        poll_interval_sec=0.01,
        lock_path=tmp_path / "lock2",
    )
    target = f"{DEFAULT_GEMINI_APP_URL}/resume42"
    res2 = asyncio.run(
        dispatcher2.dispatch("prompt", "follow up", new_chat=False, chat_url=target)
    )
    assert res2.status == STATUS_OK
    assert page2.goto_calls == [target]
    assert res2.chat_url == target


def test_model_preference_switches_to_pro_and_gracefully_falls_back(tmp_path: Path) -> None:
    store = _write_test_selectors(tmp_path)

    page1 = _FakePage(model_label="2.5 Flash", model_options=["2.5 Flash", "2.5 Pro"])
    dispatcher1 = GeminiDispatcher(
        _FakeCDPClient(page1),
        selector_store=store,
        outputs_dir=tmp_path / "out1",
        poll_interval_sec=0.01,
        lock_path=tmp_path / "lock1",
    )
    res1 = asyncio.run(dispatcher1.dispatch("prompt", "analyze", model_preference="pro"))
    assert res1.status == STATUS_OK
    assert res1.active_model == "2.5 Pro"

    page2 = _FakePage(model_label="", model_options=[])
    dispatcher2 = GeminiDispatcher(
        _FakeCDPClient(page2),
        selector_store=store,
        outputs_dir=tmp_path / "out2",
        poll_interval_sec=0.01,
        lock_path=tmp_path / "lock2",
    )
    res2 = asyncio.run(dispatcher2.dispatch("prompt", "analyze", model_preference="pro"))
    assert res2.status == STATUS_OK
    assert res2.active_model == ""


def test_thinking_indicator_and_min_stable_sec_and_thought_stripping(tmp_path: Path) -> None:
    store = _write_test_selectors(tmp_path)
    page = _FakePage(
        thinking_polls=3,
        response_html="<model-thoughts><p>hidden chain</p></model-thoughts><p>Clean Result</p>",
    )
    dispatcher = GeminiDispatcher(
        _FakeCDPClient(page),
        selector_store=store,
        outputs_dir=tmp_path / "out",
        poll_interval_sec=0.02,
        min_stable_sec=0.12,
        lock_path=tmp_path / "lock",
    )
    t0 = time.monotonic()
    res = asyncio.run(dispatcher.dispatch("prompt", "deep question"))
    elapsed = time.monotonic() - t0
    assert res.status == STATUS_OK
    assert res.text == "Clean Result"
    assert "hidden chain" not in res.text
    assert page.thinking_polls_remaining == 0
    assert elapsed >= 0.12


def test_cli_dry_run_supports_new_session_and_model_flags() -> None:
    sample_chat = f"{DEFAULT_GEMINI_APP_URL}/abc"
    proc = subprocess.run(
        [
            sys.executable,
            str(CLI_PATH),
            "--dry-run",
            "--mode",
            "prompt",
            "--prompt",
            "ping",
            "--keep-chat",
            "--chat-url",
            sample_chat,
            "--model-pref",
            "thinking",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == "DRY_RUN"
    assert payload["chat_url"] == sample_chat
    assert payload["active_model"] == ""


def test_clean_model_label_strips_material_icons_and_whitespace(tmp_path: Path) -> None:
    assert clean_model_label("Neon\nkeyboard_arrow_down") == "Neon"
    assert clean_model_label("  2.5 Pro   expand_more \n") == "2.5 Pro"
    assert clean_model_label("Helium ARROW_DROP_DOWN") == "Helium"

    store = _write_test_selectors(tmp_path)
    page = _FakePage(
        model_label="Neon\nkeyboard_arrow_down",
        response_html="<p>APPLE</p>",
    )
    dispatcher = GeminiDispatcher(
        _FakeCDPClient(page),
        selector_store=store,
        outputs_dir=tmp_path / "out",
        poll_interval_sec=0.01,
        lock_path=tmp_path / "lock",
    )
    res = asyncio.run(dispatcher.dispatch("prompt", "Reply APPLE", model_preference="auto"))
    assert res.status == STATUS_OK
    assert res.active_model == "Neon"


def test_soft_error_interception_and_long_reply_exemption(tmp_path: Path) -> None:
    assert detect_soft_error("I encountered an error doing what you asked.") is not None
    assert detect_soft_error("我只是一个语言模型，理解不了这个问题。") is not None
    assert detect_soft_error("Something went wrong. Please try again.") is not None
    long_ok = (
        "In our debugging guide, if you ever see the message 'something went wrong' "
        "or '我只是一个语言模型' in logs, you should inspect the request payload, "
        "verify Quill contenteditable keyboard injection, check network timing, "
        "and confirm the send button transitioned from disabled to enabled cleanly."
    )
    assert len(long_ok) > 220
    assert detect_soft_error(long_ok) is None

    store = _write_test_selectors(tmp_path)
    for bad_reply in (
        "I encountered an error doing what you asked.",
        "我只是一个语言模型，无法回答这个问题。",
    ):
        page = _FakePage(response_html=f"<p>{bad_reply}</p>")
        dispatcher = GeminiDispatcher(
            _FakeCDPClient(page),
            selector_store=store,
            outputs_dir=tmp_path / "out_err",
            poll_interval_sec=0.01,
            lock_path=tmp_path / "lock_err",
        )
        res = asyncio.run(dispatcher.dispatch("prompt", "hello", model_preference="auto"))
        assert res.status == STATUS_ERROR
        assert res.error is not None and "soft error" in res.error.lower()

    ok_page = _FakePage(response_html=f"<p>{long_ok}</p>")
    ok_dispatcher = GeminiDispatcher(
        _FakeCDPClient(ok_page),
        selector_store=store,
        outputs_dir=tmp_path / "out_ok",
        poll_interval_sec=0.01,
        lock_path=tmp_path / "lock_ok",
    )
    ok_res = asyncio.run(ok_dispatcher.dispatch("prompt", "explain", model_preference="auto"))
    assert ok_res.status == STATUS_OK
    assert ok_res.error is None


def test_contenteditable_composer_uses_keyboard_insert_instead_of_fill(tmp_path: Path) -> None:
    class _FakeKeyboard:
        def __init__(self, composer: _FakeElement) -> None:
            self._composer = composer
            self.pressed: list[str] = []
            self.inserted: list[str] = []

        async def press(self, key: str) -> None:
            self.pressed.append(key)
            if key == "Backspace":
                self._composer._text = ""

        async def insert_text(self, text: str) -> None:
            self.inserted.append(text)
            self._composer._text = text

    class _ContentEditableComposer(_FakeElement):
        async def get_attribute(self, name: str) -> Optional[str]:
            if name == "contenteditable":
                return "true"
            return None

    store = _write_test_selectors(tmp_path)
    page = _FakePage(response_html="<p>APPLE</p>")
    ce_composer = _ContentEditableComposer(visible=True, text="stale draft")
    page.composer = ce_composer
    page.keyboard = _FakeKeyboard(ce_composer)  # type: ignore[attr-defined]

    dispatcher = GeminiDispatcher(
        _FakeCDPClient(page),
        selector_store=store,
        outputs_dir=tmp_path / "out_ce",
        poll_interval_sec=0.01,
        lock_path=tmp_path / "lock_ce",
    )
    res = asyncio.run(
        dispatcher.dispatch("prompt", "Reply with the exact word: APPLE", model_preference="auto")
    )
    assert res.status == STATUS_OK
    assert res.text == "APPLE"
    assert ce_composer.filled == []
    assert page.keyboard.pressed == ["Control+A", "Backspace"]  # type: ignore[attr-defined]
    assert page.keyboard.inserted == ["Reply with the exact word: APPLE"]  # type: ignore[attr-defined]


def test_model_priority_lock_switches_and_warns_on_missing_dom(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = _write_test_selectors(tmp_path)

    # Custom priority prefers Thinking over Pro
    page1 = _FakePage(
        model_label="2.5 Flash",
        model_options=["2.5 Flash", "2.5 Pro", "2.5 Thinking"],
    )
    dispatcher1 = GeminiDispatcher(
        _FakeCDPClient(page1),
        selector_store=store,
        outputs_dir=tmp_path / "out_mp1",
        poll_interval_sec=0.01,
        lock_path=tmp_path / "lock_mp1",
    )
    res1 = asyncio.run(
        dispatcher1.dispatch(
            "prompt",
            "deep reasoning",
            model_preference="pro",
            model_priority=["Thinking", "Pro"],
        )
    )
    assert res1.status == STATUS_OK
    assert res1.active_model == "2.5 Thinking"

    # Missing model switcher trigger logs warning and proceeds without looping
    caplog.clear()
    page2 = _FakePage(model_label="", model_options=[])
    dispatcher2 = GeminiDispatcher(
        _FakeCDPClient(page2),
        selector_store=store,
        outputs_dir=tmp_path / "out_mp2",
        poll_interval_sec=0.01,
        lock_path=tmp_path / "lock_mp2",
    )
    with caplog.at_level("WARNING", logger="gemini_web_bridge.dispatcher"):
        res2 = asyncio.run(
            dispatcher2.dispatch(
                "prompt",
                "proceed",
                model_preference="pro",
                model_priority=["Thinking", "Pro"],
            )
        )
    assert res2.status == STATUS_OK
    assert res2.active_model == ""
    assert any("model switcher trigger not found" in r.message.lower() for r in caplog.records)

    # Trigger visible but no matching highest-tier option logs warning and continues
    caplog.clear()
    page3 = _FakePage(model_label="2.5 Flash", model_options=["2.5 Flash", "2.5 Flash-Lite"])
    dispatcher3 = GeminiDispatcher(
        _FakeCDPClient(page3),
        selector_store=store,
        outputs_dir=tmp_path / "out_mp3",
        poll_interval_sec=0.01,
        lock_path=tmp_path / "lock_mp3",
    )
    with caplog.at_level("WARNING", logger="gemini_web_bridge.dispatcher"):
        res3 = asyncio.run(
            dispatcher3.dispatch(
                "prompt",
                "proceed",
                model_preference="pro",
                model_priority=["Thinking", "Pro"],
            )
        )
    assert res3.status == STATUS_OK
    assert res3.active_model == "2.5 Flash"
    assert any("no matching highest-tier model option" in r.message.lower() for r in caplog.records)


def test_refusal_soft_error_variants_suppress_text(tmp_path: Path) -> None:
    store = _write_test_selectors(tmp_path)
    variants = (
        "I'm having a hard time fulfilling your request.",
        "i\u2019m HAVING A HARD TIME fulfilling your request!",
        "I cannot assist with that.",
        "抱歉，我无法完成这个请求。",
    )
    for idx, bad_reply in enumerate(variants):
        assert detect_soft_error(bad_reply) is not None
        page = _FakePage(response_html=f"<p>{bad_reply}</p>")
        dispatcher = GeminiDispatcher(
            _FakeCDPClient(page),
            selector_store=store,
            outputs_dir=tmp_path / f"out_ref_{idx}",
            poll_interval_sec=0.01,
            lock_path=tmp_path / f"lock_ref_{idx}",
        )
        res = asyncio.run(dispatcher.dispatch("prompt", "hello", model_preference="auto"))
        assert res.status == STATUS_ERROR
        assert res.text == ""
        assert res.error is not None and "soft error" in res.error.lower()


def test_stop_button_growth_stall_abort_page_error_and_timeout_click(tmp_path: Path) -> None:
    sel_path = tmp_path / "selectors_stop.json"
    sel_path.write_text(
        json.dumps(
            {
                "composer_input": ["composer"],
                "send_button": ["send"],
                "stop_button": ["stop"],
                "assistant_response": ["response"],
                "image_tool_trigger": ["img_btn"],
                "video_tool_trigger": ["vid_btn"],
                "generated_images": ["gen_img"],
                "generated_videos": ["gen_vid"],
                "download_button": ["dl_btn"],
                "login_prompt": ["login"],
                "captcha_or_rate_limit": ["captcha"],
                "model_switcher_trigger": ["model_trigger"],
                "model_option_items": ["model_option"],
                "model_tier_keywords": ["Pro", "Thinking"],
                "thinking_indicator": ["thinking"],
                "thinking_blocks": ["model-thoughts"],
                "page_error_alert": ["alert"],
            }
        ),
        encoding="utf-8",
    )
    store = SelectorStore(path=sel_path)

    class _DynamicPollPage(_FakePage):
        def __init__(self, states: list[dict[str, Any]], **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self._states = states
            self._idx = 0
            self.stop_el = _FakeElement(visible=False)

        def _current_state(self) -> dict[str, Any]:
            if not self.submitted:
                return {}
            st = self._states[min(self._idx, len(self._states) - 1)]
            if self._idx < len(self._states) - 1:
                self._idx += 1
            return st

        def locator(self, selector: str) -> Any:
            if selector == "stop":
                st = self._current_state()
                self.stop_el._visible = bool(st.get("stop", False))
                self._last_st = st
                return self.stop_el
            if selector == "alert":
                err = getattr(self, "_last_st", {}).get("alert", "")
                return _FakeElement(visible=bool(err), text=err)
            if selector == "response":
                if not self.submitted:
                    return _FakeListLocator([])
                html = getattr(self, "_last_st", {}).get("html", "")
                if not html:
                    return _FakeListLocator([])
                return _FakeListLocator([_FakeElement(visible=True, html=html)])
            return super().locator(selector)

    # 1. Stop visible while text grows -> continues waiting and succeeds after Stop disappears
    page_grow = _DynamicPollPage(
        states=[
            {"stop": True, "html": "<p>part 1</p>"},
            {"stop": True, "html": "<p>part 1 part 2</p>"},
            {"stop": False, "html": "<p>part 1 part 2 final</p>"},
            {"stop": False, "html": "<p>part 1 part 2 final</p>"},
        ]
    )
    d_grow = GeminiDispatcher(
        _FakeCDPClient(page_grow),
        selector_store=store,
        outputs_dir=tmp_path / "out_grow",
        poll_interval_sec=0.01,
        stability_checks=2,
        stall_grace_sec=0.03,
        lock_path=tmp_path / "lock_grow",
    )
    r_grow = asyncio.run(d_grow.dispatch("prompt", "stream", timeout_sec=1.0, model_preference="auto"))
    assert r_grow.status == STATUS_OK
    assert r_grow.text == "part 1 part 2 final"

    # 2. Stop appeared then disappeared with no valid body -> stalls and aborts early
    page_stall = _DynamicPollPage(
        states=[
            {"stop": True, "html": ""},
            {"stop": False, "html": ""},
        ]
    )
    d_stall = GeminiDispatcher(
        _FakeCDPClient(page_stall),
        selector_store=store,
        outputs_dir=tmp_path / "out_stall",
        poll_interval_sec=0.01,
        stall_grace_sec=0.03,
        lock_path=tmp_path / "lock_stall",
    )
    t0 = time.monotonic()
    r_stall = asyncio.run(d_stall.dispatch("prompt", "hang", timeout_sec=2.0, model_preference="auto"))
    elapsed_stall = time.monotonic() - t0
    assert r_stall.status == STATUS_ERROR
    assert "stalled" in (r_stall.error or "").lower()
    assert elapsed_stall < 0.8

    # 3. Page error alert visible when Stop disappears -> aborts immediately
    page_err = _DynamicPollPage(
        states=[
            {"stop": False, "html": "", "alert": "Something went wrong. Please try again."},
        ]
    )
    d_err = GeminiDispatcher(
        _FakeCDPClient(page_err),
        selector_store=store,
        outputs_dir=tmp_path / "out_perr",
        poll_interval_sec=0.01,
        stall_grace_sec=0.5,
        lock_path=tmp_path / "lock_perr",
    )
    r_err = asyncio.run(d_err.dispatch("prompt", "err", timeout_sec=2.0, model_preference="auto"))
    assert r_err.status == STATUS_ERROR
    assert "page error" in (r_err.error or "").lower()

    # 4. Hard timeout while Stop button is still visible -> clicks Stop and returns STATUS_TIMEOUT
    page_to = _DynamicPollPage(
        states=[{"stop": True, "html": "<p>still thinking...</p>"}]
    )
    d_to = GeminiDispatcher(
        _FakeCDPClient(page_to),
        selector_store=store,
        outputs_dir=tmp_path / "out_to",
        poll_interval_sec=0.01,
        stall_grace_sec=0.03,
        lock_path=tmp_path / "lock_to",
    )
    r_to = asyncio.run(d_to.dispatch("prompt", "slow", timeout_sec=0.06, model_preference="auto"))
    assert r_to.status == STATUS_TIMEOUT
    assert page_to.stop_el.clicks >= 1
    assert "stop_clicked=True" in (r_to.error or "")


def test_cdp_client_cold_start_backoff_retry_and_offline_fast_degrade(tmp_path: Path) -> None:
    from unittest import mock
    from gemini_web_bridge.cdp_client import GeminiCDPClient

    # 1. Offline fast-probe degrades immediately without invoking Playwright
    factory_called = False

    def _should_not_be_called() -> Any:
        nonlocal factory_called
        factory_called = True
        raise AssertionError("Playwright must not be launched when CDP port probe fails")

    offline_client = GeminiCDPClient(
        cdp_url="http://127.0.0.1:9222",
        selectors_path=tmp_path / "missing_selectors.json",
        connect_retries=1,
        connect_backoff_sec=0.01,
        fast_probe_timeout_sec=0.05,
        enable_fast_probe=True,
        playwright_factory=_should_not_be_called,
    )
    with mock.patch(
        "gemini_web_bridge.cdp_client._probe_cdp_port_async",
        new=mock.AsyncMock(return_value=(False, "ConnectionRefusedError: refused")),
    ):
        health = asyncio.run(offline_client.check_health())
    assert not health.ok
    assert health.status == "NEED_HUMAN_BROWSER"
    assert not factory_called

    # 2. Transient connect_over_cdp failure retries with exponential backoff and succeeds;
    #    close() only stops Playwright and never closes external browser/context/page.
    attempts = 0
    stop_calls = 0
    browser_closed = False

    class _FakeBrowser:
        contexts: list[Any] = []

        def is_connected(self) -> bool:
            return True

        async def close(self) -> None:
            nonlocal browser_closed
            browser_closed = True

    class _FakeChromium:
        async def connect_over_cdp(self, url: str, timeout: int = 0) -> Any:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise ConnectionError(f"transient cold start failure #{attempts}")
            return _FakeBrowser()

    class _FakePW:
        def __init__(self) -> None:
            self.chromium = _FakeChromium()

        async def start(self) -> "_FakePW":
            return self

        async def stop(self) -> None:
            nonlocal stop_calls
            stop_calls += 1

    retry_client = GeminiCDPClient(
        cdp_url="http://127.0.0.1:9222",
        connect_retries=2,
        connect_backoff_sec=0.01,
        connect_backoff_max_sec=0.05,
        enable_fast_probe=False,
        playwright_factory=_FakePW,
    )
    browser = asyncio.run(retry_client.connect())
    assert browser is not None
    assert attempts == 3
    assert stop_calls == 2  # failed attempts cleaned up cleanly
    asyncio.run(retry_client.close())
    assert stop_calls == 3
    assert not browser_closed


def test_cli_emit_json_survives_gbk_stream_with_unicode_and_emoji() -> None:
    import io
    from gemini_web_bridge.cli import _emit_json

    buf = io.BytesIO()
    gbk_stream = io.TextIOWrapper(buf, encoding="gbk", errors="strict")
    payload = {"status": "OK", "text": "✅ 架构审查通过 🚀 — Neon"}
    _emit_json(payload, stream=gbk_stream)
    gbk_stream.flush()
    decoded = json.loads(buf.getvalue().decode("gbk"))
    assert decoded == payload


def test_model_priority_neon_already_in_priority_does_not_warn_when_no_higher_option(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = _write_test_selectors(tmp_path)
    page = _FakePage(
        model_label="Neon",
        model_options=["Neon", "2.5 Flash"],
        response_html="<p>OK</p>",
    )
    dispatcher = GeminiDispatcher(
        _FakeCDPClient(page),
        selector_store=store,
        outputs_dir=tmp_path / "out_neon",
        poll_interval_sec=0.01,
        lock_path=tmp_path / "lock_neon",
    )
    with caplog.at_level("WARNING", logger="gemini_web_bridge.dispatcher"):
        res = asyncio.run(
            dispatcher.dispatch(
                "prompt",
                "check model",
                model_preference="pro",
                model_priority=["Pro", "Thinking", "Deep Think", "Advanced", "Ultra", "Neon"],
            )
        )
    assert res.status == STATUS_OK
    assert res.active_model == "Neon"
    assert not any(
        "no matching highest-tier model option" in r.message.lower() for r in caplog.records
    )


def test_disabled_stop_button_and_stale_thinking_indicator_complete_cleanly(
    tmp_path: Path,
) -> None:
    store = _write_test_selectors(tmp_path)

    class _DisabledStopPage(_FakePage):
        def locator(self, selector: str) -> Any:
            if selector == "stop":
                el = _FakeElement(visible=True)

                async def _disabled() -> bool:
                    return True

                el.is_disabled = _disabled  # type: ignore[method-assign]
                return el
            return super().locator(selector)

    page1 = _DisabledStopPage(response_html="<p>Done with disabled stop</p>")
    d1 = GeminiDispatcher(
        _FakeCDPClient(page1),
        selector_store=store,
        outputs_dir=tmp_path / "out_dis_stop",
        poll_interval_sec=0.01,
        stability_checks=2,
        lock_path=tmp_path / "lock_dis_stop",
    )
    res1 = asyncio.run(d1.dispatch("prompt", "hi", timeout_sec=0.5, model_preference="auto"))
    assert res1.status == STATUS_OK
    assert res1.text == "Done with disabled stop"

    class _StaleThinkingPage(_FakePage):
        def locator(self, selector: str) -> Any:
            if selector == "thinking" and self.submitted:
                return _FakeElement(visible=True)
            return super().locator(selector)

    page2 = _StaleThinkingPage(response_html="<p>Stable answer despite stale spinner</p>")
    d2 = GeminiDispatcher(
        _FakeCDPClient(page2),
        selector_store=store,
        outputs_dir=tmp_path / "out_stale_think",
        poll_interval_sec=0.01,
        stability_checks=2,
        thinking_stale_grace_sec=0.08,
        lock_path=tmp_path / "lock_stale_think",
    )
    res2 = asyncio.run(d2.dispatch("prompt", "hi", timeout_sec=1.0, model_preference="auto"))
    assert res2.status == STATUS_OK
    assert res2.text == "Stable answer despite stale spinner"
