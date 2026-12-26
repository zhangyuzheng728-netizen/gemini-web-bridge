"""Offline tests for speed optimizations, false-positive captcha guard, and zombie lock recovery."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any, Optional

from gemini_web_bridge import mcp_server
from gemini_web_bridge.cdp_client import _read_page_text_async
from gemini_web_bridge.dispatcher import (
    CrossProcessFileLock,
    DEFAULT_GEMINI_APP_URL,
    GeminiDispatcher,
)
from gemini_web_bridge.models import HealthResult, STATUS_OK
from gemini_web_bridge.selectors import SelectorStore


class _El:
    def __init__(
        self,
        *,
        visible: bool = True,
        text: str = "",
        html: str = "",
        attrs: Optional[dict[str, str]] = None,
        on_click: Any = None,
    ) -> None:
        self._visible = visible
        self._text = text
        self._html = html
        self._attrs = attrs or {}
        self._on_click = on_click
        self.clicks = 0

    @property
    def first(self) -> "_El":
        return self

    async def count(self) -> int:
        return 1 if self._visible else 0

    def nth(self, idx: int) -> "_El":
        return self

    async def is_visible(self) -> bool:
        return self._visible

    async def click(self) -> None:
        self.clicks += 1
        if callable(self._on_click):
            self._on_click()

    async def fill(self, _text: str) -> None:
        return None

    async def press(self, _key: str) -> None:
        return None

    async def inner_text(self) -> str:
        return self._text

    async def text_content(self) -> str:
        return self._text

    async def inner_html(self) -> str:
        return self._html

    async def get_attribute(self, name: str) -> Optional[str]:
        return self._attrs.get(name)

    async def is_disabled(self) -> bool:
        return False

    def locator(self, _sel: str) -> "_ListLoc":
        return _ListLoc([])


class _ListLoc:
    def __init__(self, items: list[_El]) -> None:
        self._items = items

    @property
    def first(self) -> _El:
        return self._items[0] if self._items else _El(visible=False)

    async def count(self) -> int:
        return len(self._items)

    def nth(self, idx: int) -> _El:
        return self._items[idx]

    async def is_visible(self) -> bool:
        return bool(self._items and self._items[0]._visible)


class _Page:
    def __init__(
        self,
        *,
        url: str = f"{DEFAULT_GEMINI_APP_URL}/abc123",
        has_new_chat_btn: bool = True,
        new_chat_updates_url: bool = True,
        model_label: str = "自动",
        model_options: Optional[list[tuple[str, str]]] = None,
        action_bar: bool = True,
    ) -> None:
        self.url = url
        self.goto_calls: list[str] = []
        self.has_new_chat_btn = has_new_chat_btn
        self.new_chat_updates_url = new_chat_updates_url
        self.model_label = model_label
        self.model_options = model_options or [
            ("自动 根据需求调整回答", "bard-mode-option-auto"),
            ("日常帮助 Helium", "bard-mode-option-helium"),
            ("更深入的分析 Neon", "bard-mode-option-neon"),
            ("lock 代码和复杂工作 Carbon", "bard-mode-option-upsell_ultra"),
        ]
        self.menu_open = False
        self.model_trigger_clicks = 0
        self.new_chat_btn = _El(
            visible=has_new_chat_btn,
            on_click=self._on_new_chat,
        )
        self.action_bar = action_bar
        self.submitted = False
        self.composer = _El(visible=True)
        self.send_btn = _El(visible=True, on_click=self._on_send)

    def _on_new_chat(self) -> None:
        if self.new_chat_updates_url:
            self.url = DEFAULT_GEMINI_APP_URL

    def _on_send(self) -> None:
        self.submitted = True

    async def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
        self.goto_calls.append(url)
        self.url = url

    async def evaluate(self, script: str, *args: Any) -> Any:
        return ""

    def locator(self, selector: str) -> Any:
        if selector == "new_chat":
            return self.new_chat_btn if self.has_new_chat_btn else _ListLoc([])
        if selector == "composer":
            return self.composer
        if selector == "send":
            return self.send_btn
        if selector == "stop":
            return _El(visible=False)
        if selector == "thinking":
            return _El(visible=False)
        if selector == "model_trigger":
            def _open_menu() -> None:
                self.model_trigger_clicks += 1
                self.menu_open = True

            return _El(visible=True, text=self.model_label, on_click=_open_menu)
        if selector == "model_option":
            if not self.menu_open:
                return _ListLoc([])
            items = []
            for label, testid in self.model_options:
                def _pick(val: str = label) -> None:
                    self.model_label = val
                    self.menu_open = False

                items.append(
                    _El(
                        visible=True,
                        text=label,
                        attrs={"data-test-id": testid},
                        on_click=_pick,
                    )
                )
            return _ListLoc(items)
        if selector == "response":
            if not self.submitted:
                return _ListLoc([])
            turn = _El(visible=True, html="<p>快速回答OK</p>")
            if self.action_bar:
                turn.locator = lambda sel: (  # type: ignore[method-assign]
                    _El(visible=True) if sel == "action_bar" else _ListLoc([])
                )
            return _ListLoc([turn])
        return _ListLoc([])


class _Client:
    def __init__(self, page: _Page) -> None:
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


def _selectors(tmp_path: Path) -> SelectorStore:
    p = tmp_path / "selectors.json"
    p.write_text(
        json.dumps(
            {
                "composer_input": ["composer"],
                "send_button": ["send"],
                "stop_button": ["stop"],
                "assistant_response": ["response"],
                "new_chat_button": ["new_chat"],
                "model_switcher_trigger": ["model_trigger"],
                "model_option_items": ["model_option"],
                "fast_model_keywords": ["自动", "Auto", "Flash", "Fast", "Helium", "日常帮助"],
                "model_tier_keywords": ["Pro", "Thinking", "Neon"],
                "thinking_indicator": ["thinking"],
                "thinking_blocks": ["model-thoughts"],
                "response_action_bar": ["action_bar"],
                "login_prompt": ["login"],
                "captcha_or_rate_limit": ["captcha"],
            }
        ),
        encoding="utf-8",
    )
    return SelectorStore(path=p)


def test_read_page_text_prefers_non_chat_eval_js() -> None:
    class _EvalPage:
        async def evaluate(self, _script: str) -> str:
            return "Header Chrome Only"

        async def inner_text(self, _sel: str, timeout: int = 1000) -> str:
            return "rate limit inside chat code block"

    text = asyncio.run(_read_page_text_async(_EvalPage()))
    assert text == "Header Chrome Only"


def test_spa_soft_new_chat_and_fallback_to_goto(tmp_path: Path) -> None:
    store = _selectors(tmp_path)

    # 1. Soft click succeeds without page.goto.
    page_soft = _Page(has_new_chat_btn=True, new_chat_updates_url=True)
    disp_soft = GeminiDispatcher(
        _Client(page_soft),
        selector_store=store,
        outputs_dir=tmp_path / "out",
        poll_interval_sec=0.01,
        lock_path=tmp_path / "l1",
    )
    res_soft = asyncio.run(disp_soft.dispatch(mode="prompt", prompt="hi", timeout_sec=10))
    assert res_soft.status == STATUS_OK
    assert page_soft.new_chat_btn.clicks == 1
    assert page_soft.goto_calls == []
    assert res_soft.timings_ms
    for key in (
        "lock_ms",
        "connect_ms",
        "prepare_ms",
        "model_ms",
        "submit_ms",
        "first_token_ms",
        "generate_ms",
        "total_sec",
    ):
        assert key in res_soft.timings_ms
        assert res_soft.timings_ms[key] >= 0

    # 2. Missing new_chat button falls back to page.goto.
    page_fb = _Page(has_new_chat_btn=False)
    disp_fb = GeminiDispatcher(
        _Client(page_fb),
        selector_store=store,
        outputs_dir=tmp_path / "out",
        poll_interval_sec=0.01,
        lock_path=tmp_path / "l2",
    )
    res_fb = asyncio.run(disp_fb.dispatch(mode="prompt", prompt="hi", timeout_sec=10))
    assert res_fb.status == STATUS_OK
    assert page_fb.goto_calls == [DEFAULT_GEMINI_APP_URL]


def test_smart_model_skip_and_switch_fast_ignores_upsell(tmp_path: Path) -> None:
    store = _selectors(tmp_path)

    # Already on 自动 -> zero dropdown click!
    page_auto = _Page(model_label="自动")
    disp_auto = GeminiDispatcher(
        _Client(page_auto),
        selector_store=store,
        outputs_dir=tmp_path / "out",
        poll_interval_sec=0.01,
        lock_path=tmp_path / "l3",
    )
    r1 = asyncio.run(
        disp_auto.dispatch(mode="prompt", prompt="hi", model_preference="fast", timeout_sec=10)
    )
    assert r1.status == STATUS_OK
    assert page_auto.model_trigger_clicks == 0

    # On Neon -> switches to 自动 when offered, skipping locked upsell Carbon.
    page_neon = _Page(model_label="Neon 高")
    disp_neon = GeminiDispatcher(
        _Client(page_neon),
        selector_store=store,
        outputs_dir=tmp_path / "out",
        poll_interval_sec=0.01,
        lock_path=tmp_path / "l4",
    )
    r2 = asyncio.run(
        disp_neon.dispatch(mode="prompt", prompt="hi", model_preference="fast", timeout_sec=10)
    )
    assert r2.status == STATUS_OK
    assert page_neon.model_trigger_clicks == 1
    assert "自动" in r2.active_model

    # On Neon with only Helium offered (no 自动) -> falls back to Helium.
    page_no_auto = _Page(
        model_label="Neon 高",
        model_options=[
            ("日常帮助 Helium", "bard-mode-option-helium"),
            ("lock 代码和复杂工作 Carbon", "bard-mode-option-upsell_ultra"),
        ],
    )
    disp_no_auto = GeminiDispatcher(
        _Client(page_no_auto),
        selector_store=store,
        outputs_dir=tmp_path / "out",
        poll_interval_sec=0.01,
        lock_path=tmp_path / "l4b",
    )
    r2b = asyncio.run(
        disp_no_auto.dispatch(mode="prompt", prompt="hi", model_preference="fast", timeout_sec=10)
    )
    assert r2b.status == STATUS_OK
    assert "Helium" in r2b.active_model

    # Already on Helium 高 -> switches cleanly to 自动 without crashing.
    page_helium_high = _Page(model_label="Helium 高")
    disp_helium_high = GeminiDispatcher(
        _Client(page_helium_high),
        selector_store=store,
        outputs_dir=tmp_path / "out",
        poll_interval_sec=0.01,
        lock_path=tmp_path / "l5",
    )
    r3 = asyncio.run(
        disp_helium_high.dispatch(mode="prompt", prompt="hi", model_preference="fast", timeout_sec=10)
    )
    assert r3.status == STATUS_OK
    assert page_helium_high.model_trigger_clicks == 1
    assert "自动" in r3.active_model


def test_zombie_lock_dead_pid_and_expired_ttl_recovery(tmp_path: Path) -> None:
    lock_file = tmp_path / ".bridge.lock"
    meta_file = tmp_path / ".bridge.lock.meta"

    # 1. Dead PID metadata is detected as stale and recovered automatically.
    lock_file.write_bytes(b"0")
    meta_file.write_text(
        json.dumps({"pid": 999999, "caller": "crashed_cli", "acquired_at": time.time()}),
        encoding="utf-8",
    )
    lock = CrossProcessFileLock(lock_file, timeout_sec=0.5, caller="tester")
    is_stale, reason = lock.is_lock_stale()
    assert is_stale is True
    assert "dead_pid=999999" in reason
    lock.acquire()
    try:
        meta_now = json.loads(meta_file.read_text(encoding="utf-8"))
        assert meta_now["pid"] == os.getpid()
        assert meta_now["caller"] == "tester"
    finally:
        lock.release()
    assert not meta_file.exists()

    # 2. Expired TTL metadata (even with live PID) is detected as stale.
    lock_file.write_bytes(b"0")
    meta_file.write_text(
        json.dumps({"pid": os.getpid(), "caller": "hung", "acquired_at": time.time() - 500}),
        encoding="utf-8",
    )
    lock_ttl = CrossProcessFileLock(lock_file, timeout_sec=0.5, stale_ttl_sec=60.0)
    is_stale_ttl, reason_ttl = lock_ttl.is_lock_stale()
    assert is_stale_ttl is True
    assert "expired_ttl" in reason_ttl
    assert lock_ttl.check_and_recover_stale_lock() is True
    assert not meta_file.exists()


def test_persistent_mcp_session_reconnects_on_closed_page() -> None:
    session = mcp_server._PersistentBridgeSession()

    class _FakeLivePage:
        def __init__(self, closed: bool) -> None:
            self._closed = closed

        def is_closed(self) -> bool:
            return self._closed

    class _FakeLiveClient:
        def __init__(self, connected: bool, closed: bool) -> None:
            self.is_connected = connected
            self.page = _FakeLivePage(closed)

    c1, _ = session.get()
    c2, _ = session.get()
    # Unconnected fake client isn't alive; inject a connected one to prove reuse.
    fake_alive = _FakeLiveClient(connected=True, closed=False)
    session._client = fake_alive  # type: ignore[assignment]
    session._dispatcher = object()  # type: ignore[assignment]
    assert session._is_alive() is True
    assert c1 is not c2  # prior disconnected placeholder rotated cleanly

    # When page closes, _is_alive becomes False triggering transparent reconnect.
    fake_alive.page = _FakeLivePage(closed=True)
    assert session._is_alive() is False


def test_mcp_persistent_dispatch_reconnects_on_returned_transport_error() -> None:
    from gemini_web_bridge.dispatcher import BridgeDispatchResult
    from gemini_web_bridge.models import STATUS_ERROR

    calls: list[str] = []

    class _MockClient:
        def __init__(self, idx: int) -> None:
            self.idx = idx
            self.is_connected = idx == 2
            self.closed = False

        async def close(self) -> None:
            self.closed = True

    class _MockDispatcher:
        def __init__(self, idx: int) -> None:
            self.idx = idx

        async def dispatch(self, **_kwargs: Any) -> BridgeDispatchResult:
            calls.append(f"d{self.idx}")
            if self.idx == 1:
                return BridgeDispatchResult(
                    status=STATUS_ERROR,
                    mode="prompt",
                    text="",
                    error="Target page, context or browser has been closed",
                )
            return BridgeDispatchResult(
                status=STATUS_OK,
                mode="prompt",
                text="recovered",
            )

    created: list[_MockClient] = []
    session = mcp_server._PersistentBridgeSession()

    def _fake_create() -> tuple[Any, Any]:
        idx = len(created) + 1
        c = _MockClient(idx)
        created.append(c)
        session._client = c  # type: ignore[assignment]
        d = _MockDispatcher(idx)
        session._dispatcher = d  # type: ignore[assignment]
        return c, d

    session._create_fresh = _fake_create  # type: ignore[method-assign]
    res = asyncio.run(mcp_server.run_dispatch("prompt", "hi", session=session))
    assert res["status"] == STATUS_OK
    assert res["text"] == "recovered"
    assert calls == ["d1", "d2"]
    assert created[0].closed is True
    assert created[1].closed is False


def test_soft_error_retries_once_on_fast_auto_and_succeeds(tmp_path: Path) -> None:
    store = _selectors(tmp_path)

    class _SoftThenOkPage(_Page):
        def __init__(self) -> None:
            super().__init__(model_label="Neon 高")
            self.attempt = 0

        def _on_send(self) -> None:
            self.attempt += 1
            self.submitted = True

        def locator(self, selector: str) -> Any:
            if selector == "response":
                if not self.submitted:
                    return _ListLoc([])
                html = (
                    "<p>我只是一个语言模型</p>"
                    if self.attempt == 1
                    else "<p>Recovered Final Answer</p>"
                )
                turn = _El(visible=True, html=html)
                turn.locator = lambda sel: (  # type: ignore[method-assign]
                    _El(visible=True) if sel == "action_bar" else _ListLoc([])
                )
                return _ListLoc([turn])
            return super().locator(selector)

    page = _SoftThenOkPage()
    disp = GeminiDispatcher(
        _Client(page),
        selector_store=store,
        outputs_dir=tmp_path / "out",
        poll_interval_sec=0.01,
        lock_path=tmp_path / "l_soft",
        max_frozen_retries=1,
    )
    res = asyncio.run(
        disp.dispatch(mode="prompt", prompt="test", model_preference="pro", timeout_sec=15)
    )
    assert res.status == STATUS_OK
    assert "Recovered Final Answer" in res.text
    assert res.timings_ms["retries"] == 1
    assert "自动" in res.active_model


def test_frozen_thinking_on_pro_falls_back_to_fast_auto(tmp_path: Path) -> None:
    store = _selectors(tmp_path)

    class _FreezeProThenOkAutoPage(_Page):
        def __init__(self) -> None:
            super().__init__(model_label="Neon 高")
            self.attempt = 0

        def _on_send(self) -> None:
            self.attempt += 1
            self.submitted = True

        def locator(self, selector: str) -> Any:
            if selector == "thinking":
                return _El(visible=(self.submitted and self.attempt == 1))
            if selector == "stop":
                return _El(visible=(self.submitted and self.attempt == 1))
            if selector == "response":
                if not self.submitted or self.attempt == 1:
                    return _ListLoc([])
                turn = _El(visible=True, html="<p>Auto Fallback OK</p>")
                turn.locator = lambda sel: (  # type: ignore[method-assign]
                    _El(visible=True) if sel == "action_bar" else _ListLoc([])
                )
                return _ListLoc([turn])
            return super().locator(selector)

    page = _FreezeProThenOkAutoPage()
    disp = GeminiDispatcher(
        _Client(page),
        selector_store=store,
        outputs_dir=tmp_path / "out",
        poll_interval_sec=0.01,
        frozen_thinking_timeout_sec=0.05,
        lock_path=tmp_path / "l_freeze",
        max_frozen_retries=1,
    )
    res = asyncio.run(
        disp.dispatch(mode="prompt", prompt="test", model_preference="pro", timeout_sec=10)
    )
    assert res.status == STATUS_OK
    assert "Auto Fallback OK" in res.text
    assert res.timings_ms["retries"] == 1
    assert "自动" in res.active_model


def test_bounded_lock_timeout_under_short_dispatch_timeout(tmp_path: Path) -> None:
    store = _selectors(tmp_path)
    lock_file = tmp_path / ".bridge.lock"
    holder = CrossProcessFileLock(lock_file, timeout_sec=1.0, caller="holder")
    holder.acquire()
    try:
        disp = GeminiDispatcher(
            _Client(_Page()),
            selector_store=store,
            outputs_dir=tmp_path / "out",
            poll_interval_sec=0.01,
            lock_path=lock_file,
            lock_timeout_sec=300.0,
        )
        t0 = time.monotonic()
        res = asyncio.run(disp.dispatch(mode="prompt", prompt="hi", timeout_sec=5.0))
        elapsed = time.monotonic() - t0
        assert res.status == "TIMEOUT"
        assert "Timed out after 5s waiting for bridge lock" in (res.error or "")
        assert elapsed < 7.0
    finally:
        holder.release()


def test_ensure_ready_recreates_when_is_connected_is_stale_true() -> None:
    class _DeadEvalPage:
        def is_closed(self) -> bool:
            return False

        async def evaluate(self, _expr: str) -> Any:
            raise RuntimeError("Target page, context or browser has been closed")

    class _StaleClient:
        def __init__(self, idx: int) -> None:
            self.idx = idx
            self.is_connected = True
            self.page = _DeadEvalPage()
            self.closed = False

        async def close(self) -> None:
            self.closed = True

    created: list[_StaleClient] = []
    session = mcp_server._PersistentBridgeSession()

    def _fake_create() -> tuple[Any, Any]:
        c = _StaleClient(len(created) + 1)
        created.append(c)
        d = object()
        session._client = c  # type: ignore[assignment]
        session._dispatcher = d  # type: ignore[assignment]
        return c, d

    session._create_fresh = _fake_create  # type: ignore[method-assign]
    c1, _ = asyncio.run(session.ensure_ready())
    c2, _ = asyncio.run(session.ensure_ready())
    assert c1 is not c2
    assert c1.closed is True
    assert c2.closed is False


def test_freeze_circuit_breaker_cooldown_expiry_corrupt_and_env(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from gemini_web_bridge.dispatcher import (
        ERROR_CODE_WEB_COOLDOWN,
        STATUS_RATE_LIMITED,
    )

    store = _selectors(tmp_path)
    lock_file = tmp_path / ".bridge.lock"
    circuit_file = tmp_path / ".bridge.circuit.json"
    now = [1000.0]

    # 1. Corrupt circuit file is ignored & tolerated.
    circuit_file.write_text("{corrupt json", encoding="utf-8")

    class _AlwaysFreezePage(_Page):
        def locator(self, selector: str) -> Any:
            if selector in ("thinking", "stop"):
                return _El(visible=self.submitted)
            if selector == "response":
                return _ListLoc([])
            return super().locator(selector)

    class _CountingClient(_Client):
        def __init__(self, page: _Page) -> None:
            super().__init__(page)
            self.health_calls = 0

        async def check_health(self, **kwargs: Any) -> HealthResult:
            self.health_calls += 1
            return await super().check_health(**kwargs)

    freeze_client = _CountingClient(_AlwaysFreezePage())
    disp_freeze = GeminiDispatcher(
        freeze_client,
        selector_store=store,
        outputs_dir=tmp_path / "out",
        poll_interval_sec=0.01,
        frozen_thinking_timeout_sec=0.04,
        max_frozen_retries=0,
        lock_path=lock_file,
        circuit_path=circuit_file,
        circuit_clock=lambda: now[0],
    )

    # Freeze #1 -> still not in cooldown (threshold=2)
    r1 = asyncio.run(disp_freeze.dispatch(mode="prompt", prompt="p1", timeout_sec=5))
    assert r1.status == "TIMEOUT"
    state1 = json.loads(circuit_file.read_text(encoding="utf-8"))
    assert state1["consecutive_freezes"] == 1
    assert state1["cooldown_until"] == 0.0

    # Freeze #2 -> triggers 30s cooldown (verify env override with 45s)
    monkeypatch.setenv("GEMINI_WEB_COOLDOWN_SEC", "45")
    r2 = asyncio.run(disp_freeze.dispatch(mode="prompt", prompt="p2", timeout_sec=5))
    assert r2.status == "TIMEOUT"
    state2 = json.loads(circuit_file.read_text(encoding="utf-8"))
    assert state2["consecutive_freezes"] == 2
    assert state2["cooldown_until"] == 1045.0

    # During cooldown: fast-reject WITHOUT calling check_health or acquiring browser!
    calls_before = freeze_client.health_calls
    t0 = time.monotonic()
    r3 = asyncio.run(disp_freeze.dispatch(mode="prompt", prompt="p3", timeout_sec=5))
    elapsed = time.monotonic() - t0
    assert elapsed < 0.2
    assert freeze_client.health_calls == calls_before
    assert r3.status == STATUS_RATE_LIMITED
    assert r3.error_code == ERROR_CODE_WEB_COOLDOWN
    assert "自动冷却中" in r3.message
    assert "45 秒后重试" in r3.message
    d3 = r3.to_dict()
    assert d3["error_code"] == ERROR_CODE_WEB_COOLDOWN
    assert d3["message"] == r3.message

    # Advance clock past cooldown -> resets consecutive_freezes and succeeds!
    now[0] = 1046.0
    ok_client = _CountingClient(_Page(model_label="自动"))
    disp_ok = GeminiDispatcher(
        ok_client,
        selector_store=store,
        outputs_dir=tmp_path / "out",
        poll_interval_sec=0.01,
        lock_path=lock_file,
        circuit_path=circuit_file,
        circuit_clock=lambda: now[0],
    )
    r4 = asyncio.run(disp_ok.dispatch(mode="prompt", prompt="p4", timeout_sec=10))
    assert r4.status == STATUS_OK
    state4 = json.loads(circuit_file.read_text(encoding="utf-8"))
    assert state4["consecutive_freezes"] == 0
    assert state4["cooldown_until"] == 0.0


def test_stop_rest_buffer_waits_before_retry_reload(tmp_path: Path) -> None:
    store = _selectors(tmp_path)
    events: list[tuple[str, float]] = []

    class _StopRestPage(_Page):
        def __init__(self) -> None:
            super().__init__(model_label="自动")
            self.attempt = 0

        def _on_send(self) -> None:
            self.attempt += 1
            self.submitted = True

        async def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
            events.append(("goto", time.monotonic()))
            await super().goto(url, wait_until=wait_until)

        def locator(self, selector: str) -> Any:
            if selector == "stop":
                return _El(
                    visible=(self.submitted and self.attempt == 1),
                    on_click=lambda: events.append(("stop", time.monotonic())),
                )
            if selector == "thinking":
                return _El(visible=(self.submitted and self.attempt == 1))
            if selector == "response":
                if not self.submitted or self.attempt == 1:
                    return _ListLoc([])
                turn = _El(visible=True, html="<p>After Rest OK</p>")
                turn.locator = lambda sel: (  # type: ignore[method-assign]
                    _El(visible=True) if sel == "action_bar" else _ListLoc([])
                )
                return _ListLoc([turn])
            return super().locator(selector)

    page = _StopRestPage()
    disp = GeminiDispatcher(
        _Client(page),
        selector_store=store,
        outputs_dir=tmp_path / "out",
        poll_interval_sec=0.01,
        frozen_thinking_timeout_sec=0.04,
        stop_rest_sec=0.12,
        max_frozen_retries=1,
        lock_path=tmp_path / "l_rest",
        circuit_path=tmp_path / "c_rest.json",
    )
    res = asyncio.run(disp.dispatch(mode="prompt", prompt="hi", timeout_sec=10))
    assert res.status == STATUS_OK
    assert "After Rest OK" in res.text
    stop_ts = [ts for name, ts in events if name == "stop"]
    goto_ts = [ts for name, ts in events if name == "goto"]
    assert stop_ts and goto_ts
    assert (goto_ts[-1] - stop_ts[0]) >= 0.10



