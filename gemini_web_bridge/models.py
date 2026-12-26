"""Typed models, constants, and result schemas for gemini_web_bridge."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Literal, Optional


class BridgeMode(str, Enum):
    """Supported dispatch modes for Gemini Web Bridge."""

    PROMPT = "prompt"
    IMAGE = "image"
    VIDEO = "video"


Mode = Literal["prompt", "image", "video"]
VALID_MODES: tuple[str, ...] = tuple(mode.value for mode in BridgeMode)


class BridgeStatus(str, Enum):
    """Normalized execution statuses returned by the bridge."""

    OK = "OK"
    NEED_HUMAN_BROWSER = "NEED_HUMAN_BROWSER"
    TIMEOUT = "TIMEOUT"
    ERROR = "ERROR"
    DRY_RUN = "DRY_RUN"


Status = Literal["OK", "NEED_HUMAN_BROWSER", "TIMEOUT", "ERROR", "DRY_RUN"]
VALID_STATUSES: tuple[str, ...] = tuple(status.value for status in BridgeStatus)

STATUS_OK = BridgeStatus.OK.value
STATUS_NEED_HUMAN_BROWSER = BridgeStatus.NEED_HUMAN_BROWSER.value
STATUS_TIMEOUT = BridgeStatus.TIMEOUT.value
STATUS_ERROR = BridgeStatus.ERROR.value
STATUS_DRY_RUN = BridgeStatus.DRY_RUN.value

DEFAULT_CDP_URL = "http://127.0.0.1:9222"
DEFAULT_GEMINI_URL = "https://gemini.google.com/app"
DEFAULT_OUTPUTS_DIR = Path(__file__).resolve().parent.parent / "outputs"
DEFAULT_SELECTORS_PATH = Path(__file__).with_name("selectors.json")


def _enum_or_str(value: str | Enum) -> str:
    return value.value if isinstance(value, Enum) else str(value)


@dataclass(frozen=True)
class BridgeConfig:
    """Runtime configuration for connecting to Chrome CDP and Gemini Web."""

    cdp_url: str = DEFAULT_CDP_URL
    gemini_url: str = DEFAULT_GEMINI_URL
    outputs_dir: Path = DEFAULT_OUTPUTS_DIR
    selectors_path: Path = DEFAULT_SELECTORS_PATH

    def __post_init__(self) -> None:
        if not isinstance(self.outputs_dir, Path):
            object.__setattr__(self, "outputs_dir", Path(self.outputs_dir))
        if not isinstance(self.selectors_path, Path):
            object.__setattr__(self, "selectors_path", Path(self.selectors_path))


@dataclass(frozen=True)
class HealthResult:
    """Structured health check result for the CDP browser and Gemini tab."""

    ok: bool
    status: str = STATUS_OK
    cdp_url: str = DEFAULT_CDP_URL
    page_url: str = ""
    logged_in: bool = False
    needs_human: bool = False
    detail: str = ""
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "status": _enum_or_str(self.status),
            "cdp_url": str(self.cdp_url),
            "page_url": str(self.page_url),
            "logged_in": bool(self.logged_in),
            "needs_human": bool(self.needs_human),
            "detail": str(self.detail),
            "error": self.error,
        }


@dataclass(frozen=True)
class DispatchResult:
    """Normalized dispatch result for prompt, image, and video operations."""

    status: str
    mode: str
    text: str = ""
    media_files: tuple[str, ...] | list[str] = field(default_factory=list)
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": _enum_or_str(self.status),
            "mode": _enum_or_str(self.mode),
            "text": str(self.text),
            "media_files": [str(item) for item in self.media_files],
            "error": self.error,
        }
