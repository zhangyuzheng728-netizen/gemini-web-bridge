"""Offline unit tests for GeminiDispatcher and media capture."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import re
from typing import Any, Callable, Optional

import pytest

from gemini_web_bridge.dispatcher import (
    GeminiDispatcher,
    html_to_markdown,
    resolve_contained_path,
    sanitize_media_filename,
)
from gemini_web_bridge.models import (
    DispatchResult,
    HealthResult,
    STATUS_ERROR,
    STATUS_NEED_HUMAN_BROWSER,
    STATUS_OK,
    STATUS_TIMEOUT,
)
from gemini_web_bridge.selectors import SelectorStore


# Minimal valid media payloads for offline byte-matching assertions
SAMPLE_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)
SAMPLE_MP4_BYTES = (
    b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
    b"\x00\x00\x00\x08free\x00\x00\x00\x10mdatFAKEVIDEO123"
)
TIMESTAMP_DIR_RE = re.compile(r"^\d{8}_\d{6}_\d{6}$")


class MockElement:
    """Pure in-memory DOM element mock supporting Playwright async locator ops."""

    def __init__(
        self,
        *,
        tag: str = "div",
        visible: bool = True,
        disabled: bool = False,
        attrs: Optional[dict[str, str]] = None,
        inner_html: str = "",
        inner_text: str = "",
        children: Optional[dict[str, list["MockElement"]]] = None,
        on_click: Optional[Callable[[], Any]] = None,
        on_fill: Optional[Callable[[str], Any]] = None,
        on_press: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self.tag = tag.lower()
        self.visible = visible
        self.disabled = disabled
        self.attrs: dict[str, str] = dict(attrs or {})
        self.inner_html_value = inner_html
        self.inner_text_value = inner_text
        self.children: dict[str, list[MockElement]] = dict(children or {})
        self.on_click = on_click
        self.on_fill = on_fill
        self.on_press = on_press
        self.value = ""
        self.clicks = 0

    @property
    def is_contenteditable(self) -> bool:
        return self.attrs.get("contenteditable", "").lower() == "true"


class MockLocator:
    """Pure in-memory mock of a Playwright async Locator."""

    def __init__(self, elements: list[MockElement]) -> None:
        self._elements = list(elements)

    async def count(self) -> int:
        return len(self._elements)

    def nth(self, index: int) -> "MockLocator":
        return MockLocator([self._elements[index]])

    @property
    def first(self) -> "MockLocator":
        return MockLocator(self._elements[:1])

    def _target(self) -> MockElement:
        if not self._elements:
            raise RuntimeError("Locator resolved to 0 elements")
        return self._elements[0]

    async def is_visible(self) -> bool:
        return bool(self._elements and self._elements[0].visible)

    async def is_disabled(self) -> bool:
        return bool(self._elements and self._elements[0].disabled)

    async def get_attribute(self, name: str) -> Optional[str]:
        if not self._elements:
            return None
        return self._elements[0].attrs.get(name)

    async def inner_html(self, timeout: Optional[int] = None) -> str:
        return self._target().inner_html_value

    async def inner_text(self, timeout: Optional[int] = None) -> str:
        return self._target().inner_text_value

    async def click(self, timeout: Optional[int] = None) -> None:
        el = self._target()
        el.clicks += 1
        if el.on_click is not None:
            res = el.on_click()
            if asyncio.iscoroutine(res):
                await res

    async def fill(self, value: str, timeout: Optional[int] = None) -> None:
        el = self._target()
        el.value = value
        el.inner_text_value = value
        if el.on_fill is not None:
            res = el.on_fill(value)
            if asyncio.iscoroutine(res):
                await res

    async def type(self, value: str, timeout: Optional[int] = None) -> None:
        await self.fill(value, timeout=timeout)

    async def press(self, key: str, timeout: Optional[int] = None) -> None:
        el = self._target()
        if el.on_press is not None:
            res = el.on_press(key)
            if asyncio.iscoroutine(res):
                await res

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        el = self._target()
        if "tagName" in expression or "isContentEditable" in expression:
            return {
                "tag": el.tag,
                "isContentEditable": el.is_contenteditable,
            }
        if "currentSrc" in expression:
            return el.attrs.get("src") or el.attrs.get("currentSrc") or ""
        return None

    def locator(self, selector: str) -> "MockLocator":
        matched: list[MockElement] = []
        for el in self._elements:
            matched.extend(el.children.get(selector, []))
        return MockLocator(matched)


class MockKeyboard:
    """In-memory mock of page.keyboard."""

    def __init__(self, page: "MockGeminiPage") -> None:
        self._page = page
        self.pressed_keys: list[str] = []
        self.inserted_texts: list[str] = []

    async def press(self, key: str) -> None:
        self.pressed_keys.append(key)
        if key == "Backspace":
            self._page.composer_element.inner_text_value = ""
        if key == "Enter":
            await self._page._trigger_submit("keyboard_enter")

    async def insert_text(self, text: str) -> None:
        self.inserted_texts.append(text)
        self._page.typed_prompts.append(text)
        self._page.composer_element.inner_text_value = text


class MockDownload:
    """In-memory mock of Playwright Download object."""

    def __init__(self, payload: bytes, suggested_filename: str) -> None:
        self._payload = payload
        self.suggested_filename = suggested_filename

    async def save_as(self, path: str | Path) -> None:
        Path(path).write_bytes(self._payload)


class _DownloadInfo:
    def __init__(self, download: MockDownload) -> None:
        self._download = download

    @property
    async def value(self) -> MockDownload:
        return self._download


class _ExpectDownloadCM:
    def __init__(self, page: "MockGeminiPage") -> None:
        self._page = page
        self._info: Optional[_DownloadInfo] = None

    async def __aenter__(self) -> _DownloadInfo:
        assert self._page.pending_download is not None
        self._info = _DownloadInfo(self._page.pending_download)
        return self._info

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


class MockGeminiPage:
    """Scriptable offline mock of a Gemini Web Playwright Page."""

    def __init__(
        self,
        *,
        url: str = "https://gemini.google.com/app",
        composer_selector: str = "rich-textarea [contenteditable='true'][role='textbox']",
        composer_tag: str = "div",
        composer_contenteditable: bool = True,
        send_selector: Optional[str] = "button[data-test-id='send-button']",
        tool_selectors: Optional[dict[str, MockElement]] = None,
        baseline_turns: Optional[list[MockElement]] = None,
        poll_steps: Optional[list[dict[str, Any]]] = None,
        fetch_responses: Optional[dict[str, tuple[bytes, str]]] = None,
        pending_download: Optional[MockDownload] = None,
        on_submit_hook: Optional[Callable[[str, str], Any]] = None,
    ) -> None:
        self.url = url
        self.body_text = "Ask Gemini"
        self.composer_selector = composer_selector
        self.send_selector = send_selector
        self.typed_prompts: list[str] = []
        self.submit_events: list[tuple[str, str]] = []
        self.tool_clicks: list[str] = []
        self.evaluate_urls: list[str] = []
        self.pending_download = pending_download
        self._fetch_responses = dict(fetch_responses or {})
        self._on_submit_hook = on_submit_hook

        self._poll_steps = list(poll_steps or [])
        self._poll_index = 0
        self._submitted = False
        self._stop_visible = False
        self._login_visible = False
        self._captcha_visible = False

        self.assistant_turns: list[MockElement] = list(baseline_turns or [])
        self.extra_elements: dict[str, list[MockElement]] = {}
        for sel, el in (tool_selectors or {}).items():
            self._wire_tool_element(sel, el)
            self.extra_elements[sel] = [el]

        attrs = {"contenteditable": "true"} if composer_contenteditable else {}
        self.composer_element = MockElement(
            tag=composer_tag,
            visible=True,
            attrs=attrs,
            on_fill=self._on_composer_fill,
            on_press=self._on_composer_press,
        )
        self.send_element = MockElement(
            tag="button",
            visible=True,
            on_click=lambda: self._trigger_submit("send_button"),
        )
        self.stop_element = MockElement(tag="button", visible=False)
        self.keyboard = MockKeyboard(self)

    def _wire_tool_element(self, selector: str, element: MockElement) -> None:
        prev_click = element.on_click

        def _click() -> Any:
            self.tool_clicks.append(selector)
            if prev_click is not None:
                return prev_click()
            return None

        element.on_click = _click

    def _on_composer_fill(self, text: str) -> None:
        self.typed_prompts.append(text)

    async def _on_composer_press(self, key: str) -> None:
        if key == "Enter":
            await self._trigger_submit("composer_enter")

    async def _trigger_submit(self, method: str) -> None:
        self._submitted = True
        latest_prompt = self.typed_prompts[-1] if self.typed_prompts else ""
        self.submit_events.append((method, latest_prompt))
        if self._on_submit_hook is not None:
            res = self._on_submit_hook(method, latest_prompt)
            if asyncio.iscoroutine(res):
                await res
        self._apply_next_step()

    def _apply_next_step(self) -> None:
        if not self._poll_steps:
            return
        idx = min(self._poll_index, len(self._poll_steps) - 1)
        step = self._poll_steps[idx]
        if self._poll_index < len(self._poll_steps) - 1:
            self._poll_index += 1

        self._stop_visible = bool(step.get("stop_visible", False))
        self.stop_element.visible = self._stop_visible
        if "url" in step:
            self.url = step["url"]
        if "body_text" in step:
            self.body_text = step["body_text"]
        if "login_visible" in step:
            self._login_visible = bool(step["login_visible"])
        if "captcha_visible" in step:
            self._captcha_visible = bool(step["captcha_visible"])
        if "turns" in step:
            self.assistant_turns = list(step["turns"])
        if "extra_elements" in step:
            for sel, els in step["extra_elements"].items():
                self.extra_elements[sel] = list(els)

    def is_closed(self) -> bool:
        return False

    def expect_download(self, timeout: Optional[int] = None) -> _ExpectDownloadCM:
        return _ExpectDownloadCM(self)

    def locator(self, selector: str) -> MockLocator:
        if selector == "body":
            return MockLocator([MockElement(tag="body", inner_text=self.body_text)])
        if selector == self.composer_selector:
            return MockLocator([self.composer_element])
        if self.send_selector and selector == self.send_selector:
            return MockLocator([self.send_element])
        if selector == "button[data-test-id='stop-button']":
            if self._submitted:
                self._apply_next_step()
            return MockLocator([self.stop_element])
        if selector == "model-response":
            return MockLocator(self.assistant_turns)
        if selector == "button:has-text('Sign in')" and self._login_visible:
            return MockLocator([MockElement(tag="button", visible=True)])
        if selector == "iframe[src*='recaptcha']" and self._captcha_visible:
            return MockLocator([MockElement(tag="iframe", visible=True)])
        if selector in self.extra_elements:
            return MockLocator(self.extra_elements[selector])
        return MockLocator([])

    async def inner_text(self, selector: str, timeout: Optional[int] = None) -> str:
        if selector == "body":
            return self.body_text
        return ""

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        if isinstance(arg, str):
            self.evaluate_urls.append(arg)
            if arg in self._fetch_responses:
                payload, mime = self._fetch_responses[arg]
                return {
                    "base64": base64.b64encode(payload).decode("ascii"),
                    "mimeType": mime,
                }
            raise RuntimeError(f"Mock fetch failed for URL: {arg}")
        return None


class MockCDPClient:
    """In-memory stand-in for GeminiCDPClient."""

    def __init__(
        self,
        page: MockGeminiPage,
        *,
        health: Optional[HealthResult] = None,
        selector_store: Optional[SelectorStore] = None,
        on_check_health: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._page = page
        self._health = health or HealthResult(
            ok=True,
            status=STATUS_OK,
            page_url=page.url,
            logged_in=True,
            needs_human=False,
            detail="OK",
        )
        self.selector_store = selector_store or SelectorStore()
        self._on_check_health = on_check_health
        self.health_checks = 0

    @property
    def page(self) -> MockGeminiPage:
        return self._page

    async def get_or_create_page(self) -> MockGeminiPage:
        return self._page

    async def check_health(self, selector_timeout_ms: int = 1000) -> HealthResult:
        self.health_checks += 1
        if self._on_check_health is not None:
            res = self._on_check_health()
            if asyncio.iscoroutine(res):
                await res
        return self._health


# ---------------------------------------------------------------------------
# 1. Validation & Markdown / Path safety helpers
# ---------------------------------------------------------------------------


def test_dispatch_validates_mode_prompt_and_timeout(tmp_path: Path) -> None:
    page = MockGeminiPage()
    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(client, outputs_dir=tmp_path, poll_interval_sec=0.01)

    async def _run() -> None:
        bad_mode = await dispatcher.dispatch("audio", "hello", timeout_sec=5.0)
        assert bad_mode.status == STATUS_ERROR
        assert bad_mode.error

        empty_prompt = await dispatcher.dispatch("prompt", "   ", timeout_sec=5.0)
        assert empty_prompt.status == STATUS_ERROR
        assert empty_prompt.error

        bad_timeout = await dispatcher.dispatch("prompt", "hello", timeout_sec=0)
        assert bad_timeout.status == STATUS_ERROR
        assert bad_timeout.error

        bool_timeout = await dispatcher.dispatch("prompt", "hello", timeout_sec=True)  # type: ignore[arg-type]
        assert bool_timeout.status == STATUS_ERROR

    asyncio.run(_run())
    assert client.health_checks == 0
    assert page.submit_events == []


def test_html_to_markdown_converts_structure_and_strips_ui_buttons() -> None:
    html = (
        "<h2>Summary</h2>"
        "<p>Hello <strong>Gemini</strong> and <em>world</em> with <code>x &lt; 1 &amp;&amp; y</code>.</p>"
        "<ul><li>First item</li><li>Second item</li></ul>"
        "<ol><li>Step one</li><li>Step two</li></ol>"
        "<blockquote>Quoted note</blockquote>"
        "<p>See <a href='https://example.com/docs'>Docs</a>.</p>"
        "<pre><code class='language-python'>def add(a, b):\n    return a + b\n</code></pre>"
        "<button aria-label='Copy code'>Copy code</button>"
        "<svg><path d='M0 0'/></svg>"
    )
    md = html_to_markdown(html)
    assert "## Summary" in md
    assert "Hello **Gemini** and *world* with `x < 1 && y`." in md
    assert "- First item" in md
    assert "- Second item" in md
    assert "1. Step one" in md
    assert "2. Step two" in md
    assert "> Quoted note" in md
    assert "[Docs](https://example.com/docs)" in md
    assert "```python\ndef add(a, b):\n    return a + b\n```" in md
    assert "Copy code" not in md


def test_path_containment_and_filename_sanitization(tmp_path: Path) -> None:
    safe_name = sanitize_media_filename(
        1,
        media_kind="image",
        mime_type="image/png",
        suggested_name="../../evil.exe",
    )
    assert safe_name == "media_01.png"

    with pytest.raises(ValueError):
        resolve_contained_path(tmp_path, "..", "escape.png")


# ---------------------------------------------------------------------------
# 2. Prompt mode dispatch
# ---------------------------------------------------------------------------


def test_prompt_mode_dispatch_waits_for_stop_and_stability_and_extracts_markdown(
    tmp_path: Path,
) -> None:
    baseline_turn = MockElement(
        tag="model-response",
        inner_html="<p>Previous turn answer</p>",
        inner_text="Previous turn answer",
    )
    streaming_turn = MockElement(
        tag="model-response",
        inner_html="<p>Working on it...</p>",
        inner_text="Working on it...",
    )
    final_turn = MockElement(
        tag="model-response",
        inner_html=(
            "<h3>Result</h3>"
            "<p>Use <strong>asyncio.Lock</strong> for serialization.</p>"
            "<button>Copy</button>"
        ),
        inner_text="Result\nUse asyncio.Lock for serialization.\nCopy",
    )

    page = MockGeminiPage(
        baseline_turns=[baseline_turn],
        poll_steps=[
            {"stop_visible": True, "turns": [baseline_turn, streaming_turn]},
            {"stop_visible": True, "turns": [baseline_turn, final_turn]},
            {"stop_visible": False, "turns": [baseline_turn, final_turn]},
            {"stop_visible": False, "turns": [baseline_turn, final_turn]},
        ],
    )
    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.005,
        stability_checks=2,
    )

    result = asyncio.run(
        dispatcher.dispatch("prompt", "Explain asyncio.Lock", timeout_sec=5.0)
    )
    assert isinstance(result, DispatchResult)
    payload = result.to_dict()
    assert set(payload.keys()) == {
        "status",
        "mode",
        "text",
        "media_files",
        "error",
        "chat_url",
        "active_model",
        "timings_ms",
    }
    assert result.status == STATUS_OK
    assert result.mode == "prompt"
    assert "### Result" in result.text
    assert "Use **asyncio.Lock** for serialization." in result.text
    assert "Copy" not in result.text
    assert result.media_files == []
    assert result.error is None
    assert page.typed_prompts == ["Explain asyncio.Lock"]
    assert page.submit_events == [("send_button", "Explain asyncio.Lock")]
    # No empty timestamp directory should be created when no media is saved
    assert list(tmp_path.iterdir()) == []


def test_prompt_mode_supports_textarea_and_enter_fallback(tmp_path: Path) -> None:
    final_turn = MockElement(
        tag="model-response",
        inner_html="",
        inner_text="Plain text fallback response",
    )
    page = MockGeminiPage(
        composer_selector="textarea[aria-label*='prompt' i]",
        composer_tag="textarea",
        composer_contenteditable=False,
        send_selector=None,
        poll_steps=[
            {"stop_visible": False, "turns": [final_turn]},
            {"stop_visible": False, "turns": [final_turn]},
        ],
    )
    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.005,
        stability_checks=2,
        selector_timeout_ms=50,
    )

    result = asyncio.run(dispatcher.dispatch("prompt", "Hello via Enter", timeout_sec=5.0))
    assert result.status == STATUS_OK
    assert result.text == "Plain text fallback response"
    assert page.submit_events == [("composer_enter", "Hello via Enter")]


def test_contenteditable_fill_failure_falls_back_to_keyboard_insert(
    tmp_path: Path,
) -> None:
    final_turn = MockElement(tag="model-response", inner_html="<p>Inserted OK</p>")
    page = MockGeminiPage(
        poll_steps=[
            {"stop_visible": False, "turns": [final_turn]},
            {"stop_visible": False, "turns": [final_turn]},
        ],
    )

    def _fail_fill(_value: str) -> None:
        raise RuntimeError("fill unsupported on rich editor")

    page.composer_element.on_fill = _fail_fill
    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.005,
        stability_checks=2,
    )

    result = asyncio.run(dispatcher.dispatch("prompt", "Fallback insert text", timeout_sec=5.0))
    assert result.status == STATUS_OK
    assert result.text == "Inserted OK"
    assert page.keyboard.inserted_texts == ["Fallback insert text"]


# ---------------------------------------------------------------------------
# 3. Image mode dispatch & media capture
# ---------------------------------------------------------------------------


def test_image_mode_captures_new_image_from_page_context_and_persists_bytes(
    tmp_path: Path,
) -> None:
    # Existing image from an earlier turn must NOT be re-captured
    old_img = MockElement(
        tag="img",
        attrs={"src": "https://lh3.googleusercontent.com/old-image.png"},
    )
    baseline_turn = MockElement(
        tag="model-response",
        inner_html="<p>Old image</p>",
        children={"img[src]": [old_img]},
    )

    blob_url = "blob:https://gemini.google.com/new-image-uuid"
    new_img = MockElement(tag="img", attrs={"src": blob_url})
    final_turn = MockElement(
        tag="model-response",
        inner_html="<p>Here is your generated image.</p>",
        children={"img[src]": [new_img]},
    )

    image_tool_btn = MockElement(tag="button", visible=True, attrs={"aria-pressed": "false"})
    page = MockGeminiPage(
        tool_selectors={"button[data-test-id*='image' i]": image_tool_btn},
        baseline_turns=[baseline_turn],
        poll_steps=[
            {"stop_visible": True, "turns": [baseline_turn, final_turn]},
            {
                "stop_visible": False,
                "turns": [baseline_turn, final_turn],
                "extra_elements": {
                    "[data-test-id*='generated-image' i] img": [new_img],
                },
            },
            {
                "stop_visible": False,
                "turns": [baseline_turn, final_turn],
                "extra_elements": {
                    "[data-test-id*='generated-image' i] img": [new_img],
                },
            },
        ],
        fetch_responses={blob_url: (SAMPLE_PNG_BYTES, "image/png")},
    )
    # Also register baseline image on page before dispatch
    page.extra_elements["model-response img[src^='https://']"] = [old_img]

    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.005,
        stability_checks=2,
        tool_selector_timeout_ms=50,
    )

    result = asyncio.run(
        dispatcher.dispatch("image", "A glowing neon fox in rain", timeout_sec=5.0)
    )
    assert result.status == STATUS_OK
    assert result.mode == "image"
    assert "Here is your generated image." in result.text
    assert page.tool_clicks == ["button[data-test-id*='image' i]"]
    assert page.evaluate_urls == [blob_url]
    assert len(result.media_files) == 1

    saved_path = Path(result.media_files[0])
    assert saved_path.is_absolute()
    assert saved_path.exists()
    assert saved_path.read_bytes() == SAMPLE_PNG_BYTES
    assert saved_path.name == "media_01.png"
    assert saved_path.parent.parent == tmp_path.resolve()
    assert TIMESTAMP_DIR_RE.match(saved_path.parent.name)


def test_image_mode_captures_data_uri_without_page_fetch(tmp_path: Path) -> None:
    data_uri = "data:image/png;base64," + base64.b64encode(SAMPLE_PNG_BYTES).decode("ascii")
    new_img = MockElement(tag="img", attrs={"src": data_uri})
    final_turn = MockElement(
        tag="model-response",
        inner_html="<p>Generated from data URI</p>",
        children={"img[src]": [new_img]},
    )

    page = MockGeminiPage(
        poll_steps=[
            {"stop_visible": False, "turns": [final_turn]},
            {"stop_visible": False, "turns": [final_turn]},
        ],
    )
    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.005,
        stability_checks=2,
        tool_selector_timeout_ms=0,
    )

    result = asyncio.run(dispatcher.dispatch("image", "A red cube", timeout_sec=5.0))
    assert result.status == STATUS_OK
    assert len(result.media_files) == 1
    assert Path(result.media_files[0]).read_bytes() == SAMPLE_PNG_BYTES
    assert page.evaluate_urls == []
    # Without a tool trigger, dispatcher ensures explicit image intent
    assert "image" in page.typed_prompts[0].lower()
    assert "A red cube" in page.typed_prompts[0]


# ---------------------------------------------------------------------------
# 4. Video mode dispatch & media capture
# ---------------------------------------------------------------------------


def test_video_mode_captures_generated_video_and_persists_under_outputs_timestamp(
    tmp_path: Path,
) -> None:
    video_url = "https://lh3.googleusercontent.com/generated/clip_01.mp4"
    video_el = MockElement(tag="video", attrs={"src": video_url})
    final_turn = MockElement(
        tag="model-response",
        inner_html="<p>Your video is ready.</p>",
        children={"video[src]": [video_el]},
    )
    video_tool_btn = MockElement(tag="button", visible=True)

    page = MockGeminiPage(
        tool_selectors={"button[data-test-id*='video' i]": video_tool_btn},
        poll_steps=[
            {"stop_visible": True, "turns": [final_turn]},
            {
                "stop_visible": False,
                "turns": [final_turn],
                "extra_elements": {"[data-test-id*='generated-video' i] video": [video_el]},
            },
            {
                "stop_visible": False,
                "turns": [final_turn],
                "extra_elements": {"[data-test-id*='generated-video' i] video": [video_el]},
            },
        ],
        fetch_responses={video_url: (SAMPLE_MP4_BYTES, "video/mp4")},
    )
    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.005,
        stability_checks=2,
        tool_selector_timeout_ms=50,
    )

    result = asyncio.run(
        dispatcher.dispatch("video", "Drone flyover of snowy mountains", timeout_sec=5.0)
    )
    assert result.status == STATUS_OK
    assert result.mode == "video"
    assert "Your video is ready." in result.text
    assert page.tool_clicks == ["button[data-test-id*='video' i]"]
    assert len(result.media_files) == 1

    saved_path = Path(result.media_files[0])
    assert saved_path.is_absolute()
    assert saved_path.exists()
    assert saved_path.read_bytes() == SAMPLE_MP4_BYTES
    assert saved_path.name == "media_01.mp4"
    assert saved_path.parent.parent == tmp_path.resolve()
    assert TIMESTAMP_DIR_RE.match(saved_path.parent.name)


def test_video_mode_supports_download_button_fallback(tmp_path: Path) -> None:
    download_btn = MockElement(tag="button", visible=True)
    final_turn = MockElement(
        tag="model-response",
        inner_html="<p>Video ready for download.</p>",
        children={"button[data-test-id*='download' i]": [download_btn]},
    )

    page = MockGeminiPage(
        poll_steps=[
            {"stop_visible": False, "turns": [final_turn]},
            {"stop_visible": False, "turns": [final_turn]},
        ],
        pending_download=MockDownload(SAMPLE_MP4_BYTES, "../../../../clip.mp4"),
    )
    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.005,
        stability_checks=2,
        tool_selector_timeout_ms=0,
    )

    result = asyncio.run(dispatcher.dispatch("video", "Ocean waves at sunset", timeout_sec=5.0))
    assert result.status == STATUS_OK
    assert len(result.media_files) == 1
    saved_path = Path(result.media_files[0])
    assert saved_path.read_bytes() == SAMPLE_MP4_BYTES
    assert saved_path.name == "media_01.mp4"
    assert saved_path.resolve().is_relative_to(tmp_path.resolve())


# ---------------------------------------------------------------------------
# 5. Single-flight asyncio.Lock serialization
# ---------------------------------------------------------------------------


def test_single_flight_lock_serializes_concurrent_dispatches(tmp_path: Path) -> None:
    events: list[tuple[str, str]] = []
    active_count = 0
    max_concurrent = 0
    turn_counter = 0

    async def _on_submit(method: str, prompt: str) -> None:
        nonlocal active_count, max_concurrent, turn_counter
        active_count += 1
        max_concurrent = max(max_concurrent, active_count)
        events.append(("start", prompt))
        await asyncio.sleep(0.05)
        turn_counter += 1
        page.assistant_turns.append(
            MockElement(
                tag="model-response",
                inner_html=f"<p>Reply to {prompt}</p>",
                inner_text=f"Reply to {prompt}",
            )
        )
        events.append(("end", prompt))
        active_count -= 1

    page = MockGeminiPage(
        poll_steps=[{"stop_visible": False}],
        on_submit_hook=_on_submit,
    )
    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.005,
        stability_checks=2,
    )

    async def _run() -> list[DispatchResult]:
        return list(
            await asyncio.gather(
                dispatcher.dispatch("prompt", "first", timeout_sec=5.0),
                dispatcher.dispatch("prompt", "second", timeout_sec=5.0),
            )
        )

    results = asyncio.run(_run())
    assert [r.status for r in results] == [STATUS_OK, STATUS_OK]
    assert max_concurrent == 1
    # Strict non-overlapping windows: first start->end completes before second start->end
    assert events[0][0] == "start"
    assert events[1][0] == "end"
    assert events[0][1] == events[1][1]
    assert events[2][0] == "start"
    assert events[3][0] == "end"
    assert events[2][1] == events[3][1]
    assert {events[0][1], events[2][1]} == {"first", "second"}


# ---------------------------------------------------------------------------
# 6. Unauthenticated / captcha circuit breaker (pre-flight & mid-generation)
# ---------------------------------------------------------------------------


def test_preflight_unauthenticated_circuit_breaker_skips_typing_and_submit(
    tmp_path: Path,
) -> None:
    page = MockGeminiPage()
    client = MockCDPClient(
        page,
        health=HealthResult(
            ok=False,
            status=STATUS_NEED_HUMAN_BROWSER,
            page_url="https://accounts.google.com/v3/signin",
            logged_in=False,
            needs_human=True,
            detail="Sign in required",
            error="Redirected to accounts.google.com",
        ),
    )
    dispatcher = GeminiDispatcher(client, outputs_dir=tmp_path, poll_interval_sec=0.005)

    result = asyncio.run(dispatcher.dispatch("prompt", "Do not send me", timeout_sec=5.0))
    assert result.status == STATUS_NEED_HUMAN_BROWSER
    assert result.mode == "prompt"
    assert result.media_files == []
    assert result.error
    assert page.typed_prompts == []
    assert page.submit_events == []


def test_mid_generation_captcha_aborts_immediately_with_need_human_browser(
    tmp_path: Path,
) -> None:
    partial_turn = MockElement(tag="model-response", inner_html="<p>Partial...</p>")
    page = MockGeminiPage(
        poll_steps=[
            {"stop_visible": True, "turns": [partial_turn]},
            {
                "stop_visible": True,
                "turns": [partial_turn],
                "captcha_visible": True,
                "body_text": "Please verify you are human to continue.",
            },
        ],
    )
    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.005,
        stability_checks=2,
    )

    result = asyncio.run(dispatcher.dispatch("prompt", "Trigger captcha", timeout_sec=5.0))
    assert result.status == STATUS_NEED_HUMAN_BROWSER
    assert result.mode == "prompt"
    assert result.media_files == []
    assert result.error


def test_mid_generation_rate_limit_text_aborts_with_need_human_browser(
    tmp_path: Path,
) -> None:
    partial_turn = MockElement(tag="model-response", inner_html="<p>Partial...</p>")
    page = MockGeminiPage(
        poll_steps=[
            {"stop_visible": True, "turns": [partial_turn]},
            {
                "stop_visible": True,
                "turns": [partial_turn],
                "body_text": "Too many requests. Rate limit reached, try again later.",
            },
        ],
    )
    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.005,
        stability_checks=2,
    )

    result = asyncio.run(dispatcher.dispatch("prompt", "Rate limit test", timeout_sec=5.0))
    assert result.status == STATUS_NEED_HUMAN_BROWSER
    assert result.error


# ---------------------------------------------------------------------------
# 7. Timeout handling & SelectorStore hot-reload
# ---------------------------------------------------------------------------


def test_timeout_returns_status_timeout_when_generation_never_stabilizes(
    tmp_path: Path,
) -> None:
    streaming_turn = MockElement(tag="model-response", inner_html="<p>Still streaming...</p>")
    page = MockGeminiPage(
        poll_steps=[
            {"stop_visible": True, "turns": [streaming_turn]},
        ],
    )
    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.01,
        stability_checks=2,
    )

    result = asyncio.run(dispatcher.dispatch("prompt", "Never finishes", timeout_sec=0.08))
    assert result.status == STATUS_TIMEOUT
    assert result.mode == "prompt"
    assert result.media_files == []
    assert result.error


def test_timeout_returns_status_timeout_when_dom_text_keeps_mutating(
    tmp_path: Path,
) -> None:
    mutating_turn = MockElement(tag="model-response", inner_html="<p>chunk 0</p>")
    counter = 0

    page = MockGeminiPage(
        poll_steps=[{"stop_visible": False, "turns": [mutating_turn]}],
    )
    orig_apply = page._apply_next_step

    def _mutate_every_poll() -> None:
        nonlocal counter
        orig_apply()
        counter += 1
        mutating_turn.inner_html_value = f"<p>chunk {counter}</p>"

    page._apply_next_step = _mutate_every_poll  # type: ignore[method-assign]
    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.01,
        stability_checks=2,
    )

    result = asyncio.run(dispatcher.dispatch("prompt", "Unstable stream", timeout_sec=0.08))
    assert result.status == STATUS_TIMEOUT
    assert result.error


def test_dispatcher_hot_reloads_selectors_on_every_dispatch(tmp_path: Path) -> None:
    selectors_file = tmp_path / "selectors.json"
    selectors_file.write_text(
        json.dumps({"composer_input": ["#v1-composer"], "send_button": ["#v1-send"]}),
        encoding="utf-8",
    )
    store = SelectorStore(path=selectors_file)

    turn1 = MockElement(tag="model-response", inner_html="<p>First</p>")
    page = MockGeminiPage(
        composer_selector="#v1-composer",
        send_selector="#v1-send",
        poll_steps=[
            {"stop_visible": False, "turns": [turn1]},
            {"stop_visible": False, "turns": [turn1]},
        ],
    )
    client = MockCDPClient(page, selector_store=store)
    dispatcher = GeminiDispatcher(
        client,
        selector_store=store,
        outputs_dir=tmp_path / "out",
        poll_interval_sec=0.005,
        stability_checks=2,
        selector_timeout_ms=50,
    )

    res1 = asyncio.run(dispatcher.dispatch("prompt", "Hello v1", timeout_sec=5.0))
    assert res1.status == STATUS_OK

    # Update selectors on disk and switch page to new selectors
    old_stat = selectors_file.stat()
    selectors_file.write_text(
        json.dumps({"composer_input": ["#v2-composer"], "send_button": ["#v2-send"]}),
        encoding="utf-8",
    )
    new_mtime = old_stat.st_mtime + 5.0
    os.utime(selectors_file, (new_mtime, new_mtime))

    turn2 = MockElement(tag="model-response", inner_html="<p>Second</p>")
    page.composer_selector = "#v2-composer"
    page.send_selector = "#v2-send"
    page._poll_steps = [
        {"stop_visible": False, "turns": [turn1, turn2]},
        {"stop_visible": False, "turns": [turn1, turn2]},
    ]
    page._poll_index = 0

    res2 = asyncio.run(dispatcher.dispatch("prompt", "Hello v2", timeout_sec=5.0))
    assert res2.status == STATUS_OK
    assert res2.text == "Second"


def test_thinking_placeholder_not_treated_as_response_until_short_reply_arrives(
    tmp_path: Path,
) -> None:
    thinking_turn = MockElement(tag="section", inner_html="<p>正在思考…</p>")
    ok_turn = MockElement(tag="section", inner_html="<p>OK</p>")
    page = MockGeminiPage(
        poll_steps=[
            {"stop_visible": True, "turns": [thinking_turn]},
            {"stop_visible": False, "turns": [thinking_turn]},
            {"stop_visible": False, "turns": [ok_turn]},
            {"stop_visible": False, "turns": [ok_turn]},
        ],
    )
    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.005,
        stability_checks=2,
        lock_path=tmp_path / "lock1",
    )

    result = asyncio.run(dispatcher.dispatch("prompt", "回复OK两字即可", timeout_sec=2.0))
    assert result.status == STATUS_OK
    assert result.text == "OK"


def test_short_reply_completes_when_action_bar_visible_despite_stale_stop_button(
    tmp_path: Path,
) -> None:
    action_bar = MockElement(tag="div", visible=True)
    completed_turn = MockElement(
        tag="section",
        inner_html="<p>你好！在的</p>",
        children={"[data-testid='chat-response-action-bar']": [action_bar]},
    )
    page = MockGeminiPage(
        poll_steps=[
            {"stop_visible": True, "turns": [completed_turn]},
            {"stop_visible": True, "turns": [completed_turn]},
        ],
    )
    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.005,
        stability_checks=2,
        lock_path=tmp_path / "lock2",
    )

    result = asyncio.run(dispatcher.dispatch("prompt", "你好", timeout_sec=2.0))
    assert result.status == STATUS_OK
    assert result.text == "你好！在的"
    assert page.stop_element.clicks == 0


def test_stuck_thinking_placeholder_timeout_reports_accurate_flags(
    tmp_path: Path,
) -> None:
    thinking_turn = MockElement(tag="section", inner_html="<p>正在思考…</p>")
    thinking_ind = MockElement(tag="div", visible=True)

    page = MockGeminiPage(
        poll_steps=[
            {"stop_visible": True, "turns": [thinking_turn]},
        ],
    )
    orig_locator = page.locator

    def _locator_with_neon_thinking(selector: str) -> MockLocator:
        if selector == "[data-testid='chat-turn-thinking']":
            return MockLocator([thinking_ind])
        return orig_locator(selector)

    page.locator = _locator_with_neon_thinking  # type: ignore[method-assign]
    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.01,
        stability_checks=2,
        lock_path=tmp_path / "lock3",
    )

    result = asyncio.run(dispatcher.dispatch("prompt", "慢请求", timeout_sec=0.08))
    assert result.status == STATUS_TIMEOUT
    assert "seen_response=False" in (result.error or "")
    assert "text_len=0" in (result.error or "")
    assert "thinking=True" in (result.error or "")


def test_completed_prompt_with_action_bar_uses_tighter_stable_window(
    tmp_path: Path,
) -> None:
    import time

    action_bar = MockElement(tag="div", visible=True)
    completed_turn = MockElement(
        tag="section",
        inner_html="<p>你好！</p>",
        children={"[data-testid='chat-response-action-bar']": [action_bar]},
    )
    page = MockGeminiPage(
        poll_steps=[
            {"stop_visible": False, "turns": [completed_turn]},
            {"stop_visible": False, "turns": [completed_turn]},
        ],
    )
    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.05,
        stability_checks=2,
        min_stable_sec=2.5,
        tool_selector_timeout_ms=0,
        lock_path=tmp_path / "lock_fast_ab",
    )

    t0 = time.monotonic()
    result = asyncio.run(
        dispatcher.dispatch("prompt", "你好", timeout_sec=5.0, model_preference="auto")
    )
    elapsed = time.monotonic() - t0
    assert result.status == STATUS_OK
    assert result.text == "你好！"
    assert elapsed < 1.2


def test_submit_verification_resubmits_once_when_first_submit_dropped(
    tmp_path: Path,
) -> None:
    final_turn = MockElement(tag="section", inner_html="<p>Delivered</p>")
    submit_count = 0

    page = MockGeminiPage(
        poll_steps=[
            {"stop_visible": False, "turns": []},
        ],
    )
    orig_trigger = page._trigger_submit

    async def _drop_first_submit(method: str) -> None:
        nonlocal submit_count
        submit_count += 1
        page.submit_events.append((method, page.typed_prompts[-1] if page.typed_prompts else ""))
        if submit_count == 1:
            # First submit silently drops: composer still holds prompt, no stop/turn.
            page.composer_element.inner_text_value = page.typed_prompts[-1]
            return
        page._submitted = True
        page.composer_element.inner_text_value = ""
        page._poll_steps = [
            {"stop_visible": False, "turns": [final_turn]},
            {"stop_visible": False, "turns": [final_turn]},
        ]
        page._poll_index = 0
        page._apply_next_step()

    _ = orig_trigger
    page._trigger_submit = _drop_first_submit  # type: ignore[method-assign]
    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.01,
        stability_checks=2,
        tool_selector_timeout_ms=0,
        lock_path=tmp_path / "lock_resubmit",
    )

    result = asyncio.run(
        dispatcher.dispatch("prompt", "Hello retry", timeout_sec=2.0, model_preference="auto")
    )
    assert result.status == STATUS_OK
    assert result.text == "Delivered"
    assert len(page.submit_events) == 2


def test_frozen_thinking_triggers_early_stop_and_auto_retry_succeeds(
    tmp_path: Path,
) -> None:
    frozen_turn = MockElement(tag="section", inner_html="<p>正在思考…</p>")
    recovered_turn = MockElement(tag="section", inner_html="<p>Recovered answer</p>")
    thinking_ind = MockElement(tag="div", visible=True)
    attempt_num = 0
    gotos: list[str] = []

    page = MockGeminiPage(
        url="https://gemini.google.com/app/stale-chat",
        poll_steps=[{"stop_visible": True, "turns": [frozen_turn]}],
    )

    async def _goto(url: str, wait_until: str = "domcontentloaded") -> None:
        gotos.append(url)
        page.url = url

    page.goto = _goto  # type: ignore[attr-defined]
    orig_locator = page.locator
    orig_trigger = page._trigger_submit

    async def _on_trigger(method: str) -> None:
        nonlocal attempt_num
        attempt_num += 1
        if attempt_num == 2:
            page._poll_steps = [
                {"stop_visible": False, "turns": [recovered_turn]},
                {"stop_visible": False, "turns": [recovered_turn]},
            ]
            page._poll_index = 0
        await orig_trigger(method)

    def _locator_with_thinking(selector: str) -> MockLocator:
        if selector == "[data-testid='chat-turn-thinking']":
            return MockLocator([thinking_ind] if attempt_num == 1 else [])
        return orig_locator(selector)

    page._trigger_submit = _on_trigger  # type: ignore[method-assign]
    page.locator = _locator_with_thinking  # type: ignore[method-assign]

    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.01,
        stability_checks=2,
        frozen_thinking_timeout_sec=0.05,
        max_frozen_retries=1,
        tool_selector_timeout_ms=0,
        lock_path=tmp_path / "lock_frozen_retry",
    )

    result = asyncio.run(
        dispatcher.dispatch("prompt", "Retry me", timeout_sec=2.0, model_preference="auto")
    )
    assert result.status == STATUS_OK
    assert result.text == "Recovered answer"
    assert attempt_num == 2
    assert page.stop_element.clicks >= 1
    assert "https://gemini.google.com/app" in gotos


def test_active_thought_growth_does_not_trigger_false_frozen_abort(
    tmp_path: Path,
) -> None:
    thought_el = MockElement(
        tag="div",
        visible=True,
        inner_text="Thinking step 1",
    )
    thought_turn = MockElement(
        tag="section",
        inner_html="<p>正在思考…</p>",
        inner_text="Thinking step 1",
    )
    answer_turn = MockElement(tag="section", inner_html="<p>Deep answer</p>")
    poll_tick = 0

    page = MockGeminiPage(
        poll_steps=[{"stop_visible": True, "turns": [thought_turn]}],
    )
    orig_apply = page._apply_next_step
    orig_locator = page.locator

    def _grow_thought() -> None:
        nonlocal poll_tick
        poll_tick += 1
        if poll_tick <= 6:
            thought_turn.inner_text_value = f"Thinking step {poll_tick}"
            orig_apply()
        else:
            page._stop_visible = False
            page.stop_element.visible = False
            page.assistant_turns = [answer_turn]

    def _locator(selector: str) -> MockLocator:
        if selector == "[data-testid='chat-turn-thinking']":
            return MockLocator([thought_el] if poll_tick <= 6 else [])
        return orig_locator(selector)

    page._apply_next_step = _grow_thought  # type: ignore[method-assign]
    page.locator = _locator  # type: ignore[method-assign]
    client = MockCDPClient(page)
    dispatcher = GeminiDispatcher(
        client,
        outputs_dir=tmp_path,
        poll_interval_sec=0.015,
        stability_checks=2,
        frozen_thinking_timeout_sec=0.04,
        max_frozen_retries=0,
        tool_selector_timeout_ms=0,
        lock_path=tmp_path / "lock_active_thought",
    )

    result = asyncio.run(
        dispatcher.dispatch("prompt", "Think deeply", timeout_sec=2.0, model_preference="auto")
    )
    assert result.status == STATUS_OK
    assert result.text == "Deep answer"
    assert page.stop_element.clicks == 0
