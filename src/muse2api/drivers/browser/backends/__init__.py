"""Browser backends. ``create_backend`` picks one from ``MUSE2API_BROWSER_BACKEND``."""

from __future__ import annotations

from .base import BrowserBackend, Engine, create_backend

__all__ = ["BrowserBackend", "Engine", "create_backend"]
