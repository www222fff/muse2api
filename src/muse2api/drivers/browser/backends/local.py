"""Legacy backend: a single Chromium process with one browser context per account."""

from __future__ import annotations

import contextlib
import logging
from typing import Any

from ....accounts.model import Account
from ....accounts.proxies import ProxyEntry
from ....config import Settings
from ..cdp import CDPSession
from ..chromium import ChromiumProcess, find_chromium
from .base import BrowserBackend, Engine

log = logging.getLogger(__name__)


class LocalBackend(BrowserBackend):
    name = "local"

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self._chromium: ChromiumProcess | None = None
        self._browser: CDPSession | None = None
        self._contexts: dict[str, str] = {}

    async def startup(self) -> None:
        exe = find_chromium(self.settings.chromium_path)
        self._chromium = ChromiumProcess(
            exe, self.settings.cdp_port, self.settings.profile_dir,
            headless=self.settings.headless, proxy=self.settings.browser_proxy,
            data_dir=self.settings.data_dir,
        )
        ws_url = await self._chromium.start()
        self._browser = await CDPSession.connect(ws_url)
        log.info("local backend ready (shared chromium, one context per account)")

    async def shutdown(self) -> None:
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._chromium is not None:
            await self._chromium.stop()

    async def health(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "ok": self._browser is not None and not self._browser.closed,
            "contexts": len(self._contexts),
        }

    def ready(self) -> bool:
        return self._browser is not None and not self._browser.closed

    async def _ensure(self) -> CDPSession:
        if self._browser is not None and not self._browser.closed:
            return self._browser
        log.info("reconnecting the shared browser / CDP session...")
        if self._chromium is None:
            message = "chromium process was never started"
            raise RuntimeError(message)
        ws_url = await self._chromium.start()
        self._browser = await CDPSession.connect(ws_url)
        self._contexts.clear()
        return self._browser

    async def acquire(self, account: Account, proxy: ProxyEntry | None) -> Engine:
        browser = await self._ensure()
        if self._chromium is None:
            message = "chromium process was never started"
            raise RuntimeError(message)
        context_id = self._contexts.get(account.id)
        if context_id is None:
            res = await browser.send(
                "Target.createBrowserContext", {"disposeOnDetach": False},
            )
            context_id = res["browserContextId"]
            self._contexts[account.id] = context_id
        return Engine(
            account_id=account.id,
            backend=self.name,
            port=self._chromium.port,
            browser=browser,
            context_id=context_id,
            owned=False,
        )

    async def release(self, engine: Engine) -> None:
        """The shared process outlives the account; only its context is disposed."""
        return None

    async def dispose_context(self, engine: Engine) -> None:
        if engine.context_id is None:
            return
        self._contexts.pop(engine.account_id, None)
        if self._browser is not None and not self._browser.closed:
            with contextlib.suppress(Exception):
                await self._browser.send(
                    "Target.disposeBrowserContext", {"browserContextId": engine.context_id},
                )

    async def reconnect(self, engine: Engine) -> Engine:
        browser = await self._ensure()
        engine.browser = browser
        if self._chromium is not None:
            engine.port = self._chromium.port
        return engine
