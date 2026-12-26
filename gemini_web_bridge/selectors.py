"""Hot-reloading selector store and multi-level visibility fallback helpers."""

from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any, Mapping, Optional, Sequence

DEFAULT_SELECTORS: dict[str, tuple[str, ...]] = {
    "composer_input": (
        "rich-textarea [contenteditable='true'][role='textbox']",
        "[role='textbox'][contenteditable='true']",
        "div[contenteditable='true'][aria-label*='prompt' i]",
        "div[contenteditable='true'][aria-label*='Gemini' i]",
        "div[contenteditable='true'][aria-label*='输入']",
        "textarea[aria-label*='prompt' i]",
        "[contenteditable='true']",
    ),
    "send_button": (
        "button[data-test-id='send-button']",
        "button[aria-label*='Send' i]",
        "button[aria-label*='Submit' i]",
        "button[aria-label*='发送']",
        "[role='button'][aria-label*='Send' i]",
        "button[type='submit']",
    ),
    "stop_button": (
        "button[data-test-id='stop-button']",
        "button[aria-label*='Stop' i]",
        "button[aria-label*='停止']",
        "[role='button'][aria-label*='Stop' i]",
    ),
    "assistant_response": (
        "model-response",
        "[data-test-id='model-response']",
        "[data-message-author-role='model']",
        "message-content",
        "article[aria-label*='Gemini' i]",
        "[role='article']",
    ),
    "image_tool_trigger": (
        "button[data-test-id*='image' i]",
        "button[aria-label*='Create image' i]",
        "button[aria-label*='Image' i]",
        "button[aria-label*='图片']",
        "button[aria-label*='图像']",
        "[role='menuitem']:has-text('Create image')",
        "[role='menuitem']:has-text('Image')",
        "[role='button']:has-text('Create image')",
        "[role='button']:has-text('Imagen')",
    ),
    "video_tool_trigger": (
        "button[data-test-id*='video' i]",
        "button[aria-label*='Create video' i]",
        "button[aria-label*='Video' i]",
        "button[aria-label*='视频']",
        "[role='menuitem']:has-text('Create video')",
        "[role='menuitem']:has-text('Video')",
        "[role='button']:has-text('Create video')",
        "[role='button']:has-text('Veo')",
    ),
    "generated_images": (
        "[data-test-id*='generated-image' i] img",
        "model-response img[src^='https://']",
        "model-response img[src^='blob:']",
        "model-response img[src^='data:image/']",
        "figure img[src]",
        "img[alt*='Generated' i]",
    ),
    "generated_videos": (
        "[data-test-id*='generated-video' i] video",
        "model-response video[src]",
        "model-response video",
        "video[src]",
        "video source[src]",
    ),
    "download_button": (
        "button[data-test-id*='download' i]",
        "button[aria-label*='Download' i]",
        "button[aria-label*='下载']",
        "[role='button'][aria-label*='Download' i]",
        "a[download]",
        "a[aria-label*='Download' i]",
    ),
    "login_prompt": (
        "[data-test-id*='sign-in' i]",
        "a[href*='accounts.google.com']",
        "button:has-text('Sign in')",
        "a:has-text('Sign in')",
        "button:has-text('登录')",
        "a:has-text('登录')",
    ),
    "captcha_or_rate_limit": (
        "iframe[src*='recaptcha']",
        "iframe[title*='reCAPTCHA' i]",
        "[id*='captcha' i]",
        "[aria-label*='captcha' i]",
        "text=/unusual traffic|too many requests|rate limit|try again later|请求过于频繁|达到上限/i",
    ),
    "model_switcher_trigger": (
        "button[data-test-id='bard-mode-menu-button']",
        "bard-mode-switcher button",
        "button[data-test-id*='model-selector' i]",
        "button[data-test-id*='mode-switcher' i]",
        "button[aria-label*='model' i]",
        "button[aria-label*='mode' i]",
        "button[aria-label*='模型']",
    ),
    "model_option_items": (
        "[role='menuitemradio']",
        "[role='menuitem']",
        "[role='option']",
        "button[data-test-id*='bard-mode-option' i]",
        ".bard-mode-list-button",
    ),
    "model_tier_keywords": (
        "Pro",
        "Thinking",
        "Deep Think",
        "Advanced",
        "Ultra",
        "Neon",
    ),
    "thinking_indicator": (
        "[data-test-id*='thinking' i][aria-busy='true']",
        "model-thoughts[aria-busy='true']",
        ".thinking-indicator",
        "[aria-label*='Thinking' i][role='progressbar']",
        "model-response [role='progressbar']",
        "model-response mat-progress-spinner",
    ),
    "thinking_blocks": (
        "model-thoughts",
        "[data-test-id*='thoughts' i]",
        "[data-test-id*='thinking-process' i]",
        ".thought-container",
        ".thoughts-content",
    ),
    "page_error_alert": (
        "[role='alert']",
        "mat-snack-bar-container",
        ".error-message",
        "[data-test-id*='error' i]",
    ),
}


class SelectorConfigError(ValueError):
    """Raised when selectors.json contains invalid JSON or an invalid schema."""


class SelectorStore:
    """Loads selector lists from JSON and hot-reloads on file mtime changes."""

    def __init__(
        self,
        path: Optional[Path | str] = None,
        defaults: Optional[Mapping[str, Sequence[str]]] = None,
    ) -> None:
        self.path: Path = (
            Path(path) if path is not None else Path(__file__).with_name("selectors.json")
        )
        source_defaults = defaults if defaults is not None else DEFAULT_SELECTORS
        self._defaults: dict[str, tuple[str, ...]] = {
            key: tuple(values) for key, values in source_defaults.items()
        }
        self._cached_stamp: Optional[tuple[int, int]] = None
        self._cached_overrides: dict[str, tuple[str, ...]] = {}

    def _reload_if_needed(self) -> None:
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            self._cached_stamp = None
            self._cached_overrides = {}
            return

        stamp = (stat.st_mtime_ns, stat.st_size)
        if self._cached_stamp == stamp:
            return

        try:
            raw_text = self.path.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise SelectorConfigError(
                f"Invalid JSON in selector config {self.path}: {exc.msg} "
                f"(line {exc.lineno}, column {exc.colno})"
            ) from exc
        except OSError as exc:
            raise SelectorConfigError(
                f"Failed to read selector config {self.path}: {exc}"
            ) from exc

        if not isinstance(parsed, dict):
            raise SelectorConfigError(
                f"Invalid selector config {self.path}: top-level JSON value must be an object"
            )

        validated: dict[str, tuple[str, ...]] = {}
        for key, value in parsed.items():
            if not isinstance(key, str) or not key.strip():
                raise SelectorConfigError(
                    f"Invalid selector config {self.path}: keys must be non-empty strings"
                )
            if not isinstance(value, list) or not all(
                isinstance(item, str) and item.strip() for item in value
            ):
                raise SelectorConfigError(
                    f"Invalid selector config {self.path}: key '{key}' must map to a list of non-empty strings"
                )
            validated[key] = tuple(item.strip() for item in value)

        self._cached_overrides = validated
        self._cached_stamp = stamp

    def get(self, key: str) -> list[str]:
        """Return selector list for key, hot-reloading JSON and falling back to defaults."""
        self._reload_if_needed()
        if key in self._cached_overrides:
            return list(self._cached_overrides[key])
        if key in self._defaults:
            return list(self._defaults[key])
        raise KeyError(f"Unknown selector key: {key!r}")

    def __getitem__(self, key: str) -> list[str]:
        return self.get(key)

    def keys(self) -> tuple[str, ...]:
        """Return all available selector keys (defaults merged with overrides)."""
        self._reload_if_needed()
        merged = dict.fromkeys(self._defaults.keys())
        for key in self._cached_overrides:
            merged[key] = None
        return tuple(merged.keys())

    def all(self) -> dict[str, list[str]]:
        """Return the full merged selector mapping after checking for hot reload."""
        self._reload_if_needed()
        merged: dict[str, list[str]] = {
            key: list(values) for key, values in self._defaults.items()
        }
        for key, values in self._cached_overrides.items():
            merged[key] = list(values)
        return merged


def _probe_visible_locator(page: Any, selector: str) -> Any:
    """Return the first visible element matching selector, or None."""
    try:
        locator = page.locator(selector)
        count = locator.count()
    except Exception:
        return None

    if count <= 0:
        return None

    for idx in range(count):
        candidate = locator.nth(idx)
        try:
            if candidate.is_visible():
                return candidate
        except Exception:
            continue
    return None


def find_first_visible(
    page: Any,
    selectors: Sequence[str],
    timeout_ms: int = 5000,
    poll_interval_ms: int = 100,
) -> Any:
    """Resolve the first visible element across a prioritized fallback selector list.

    Checks all candidate selectors in order and polls until one becomes visible
    or `timeout_ms` elapses. Returns the matching Playwright Locator or None.
    """
    candidates = [sel for sel in selectors if isinstance(sel, str) and sel.strip()]
    if not candidates:
        return None

    timeout_sec = max(0.0, timeout_ms / 1000.0)
    poll_sec = max(0.01, poll_interval_ms / 1000.0)
    deadline = time.monotonic() + timeout_sec

    while True:
        for selector in candidates:
            matched = _probe_visible_locator(page, selector)
            if matched is not None:
                return matched

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(poll_sec, remaining))
