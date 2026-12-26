"""Ensure package import works from the standalone repo root without shadowing stdlib ``selectors``."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_PKG_DIR = _REPO_ROOT / "gemini_web_bridge"

_cleaned: list[str] = []
for _entry in sys.path:
    try:
        _resolved = Path(_entry or ".").resolve()
    except OSError:
        _cleaned.append(_entry)
        continue
    if _resolved != _PKG_DIR:
        _cleaned.append(_entry)

if str(_REPO_ROOT) not in _cleaned:
    _cleaned.insert(0, str(_REPO_ROOT))

sys.path[:] = _cleaned

_loaded_selectors = sys.modules.get("selectors")
if _loaded_selectors is not None:
    _sel_file = getattr(_loaded_selectors, "__file__", "") or ""
    try:
        if _sel_file and Path(_sel_file).resolve().parent == _PKG_DIR:
            del sys.modules["selectors"]
            importlib.import_module("selectors")
    except OSError:
        pass
