"""Pluggable browser backends: one engine per account.

``local``      — legacy: one Chromium for everyone, one browser context per account.
                 Kept for tests and as a rollback path; it cannot give an account its
                 own egress, so the driver refuses bound accounts on it.
``local-fp``   — one fingerprint-chromium process per account (own user-data-dir,
                 own fingerprint arguments, own proxy). No GUI required.
``ant``        — drives a running Ant Browser launch API, which manages profiles and
                 Chromium processes itself.

A backend hands out :class:`Engine` objects. The driver only ever talks to an engine,
so the tab logic stays identical across backends.
"""

from __future__ import annotations

import abc
import time
from dataclasses import dataclass, field
from typing import Any

from ....accounts.model import Account
from ....accounts.proxies import ProxyEntry
from ....config import Settings
from ..cdp import CDPSession


@dataclass
class Engine:
    """One browser endpoint owned by (or shared with) an account."""

    account_id: str
    backend: str
    port: int
    browser: CDPSession
    cdp_host: str = "127.0.0.1"
    """Host that answers DevTools for this engine."""
    cdp_port: int = 0
    """DevTools port override. Defaults to the engine's own port."""
    context_id: str | None = None
    profile_id: str | None = None
    owned: bool = False
    """True when ``release`` must stop the process (per-account backends)."""
    ws_url: str = ""
    proxy_route: tuple[str, str] | None = field(default=None, repr=False)
    started_at: float = field(default_factory=time.time)
    last_used_at: float = field(default_factory=time.time)

    def touch(self) -> None:
        self.last_used_at = time.time()

    @property
    def alive(self) -> bool:
        return not self.browser.closed


class BrowserBackend(abc.ABC):
    name = "base"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @abc.abstractmethod
    async def startup(self) -> None: ...

    @abc.abstractmethod
    async def shutdown(self) -> None: ...

    @abc.abstractmethod
    async def health(self) -> dict[str, Any]: ...

    @abc.abstractmethod
    async def acquire(self, account: Account, proxy: ProxyEntry | None) -> Engine:
        """Start (or reuse) the browser for this account."""

    @abc.abstractmethod
    async def release(self, engine: Engine) -> None:
        """Drop the engine; only owned engines are stopped."""

    async def dispose_context(self, engine: Engine) -> None:
        """Tear down the account's cookie jar, when the backend isolates by context."""
        return None

    async def reconnect(self, engine: Engine) -> Engine:
        """Re-establish the CDP session after a transport failure."""
        return engine

    def ready(self) -> bool:
        return True


def create_backend(settings: Settings) -> BrowserBackend:
    choice = settings.browser_backend
    if choice == "ant":
        from .ant import AntBackend  # noqa: PLC0415 - lazy: only when selected

        return AntBackend(settings)
    if choice == "local-fp":
        from .local_fp import LocalFingerprintBackend  # noqa: PLC0415 - lazy

        return LocalFingerprintBackend(settings)
    from .local import LocalBackend  # noqa: PLC0415 - legacy fallback

    return LocalBackend(settings)
