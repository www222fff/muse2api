"""Per-account Chromium backend: one fingerprint-chromium process per account.

This is the Ant Browser model without the GUI: each account gets its own user data
directory, its own ``--fingerprint`` seed and its own ``--proxy-server``, so accounts
cannot share cookies, canvas noise or egress. It runs on a headless server.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from ....accounts.model import Account
from ....accounts.proxies import ProxyEntry
from ....config import Settings
from ..cdp import CDPSession
from ..chromium import ChromiumProcess, find_chromium, free_port
from .base import BrowserBackend, Engine

log = logging.getLogger(__name__)


class LocalFingerprintBackend(BrowserBackend):
    name = "local-fp"

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self._procs: dict[str, ChromiumProcess] = {}

    async def startup(self) -> None:
        # Nothing to start: each account's browser is created on first use.
        log.info("local-fp backend ready (one chromium per account)")

    async def shutdown(self) -> None:
        for account_id, proc in list(self._procs.items()):
            try:
                await proc.stop()
            except Exception:  # noqa: BLE001 - shutdown must not fail on one process
                log.warning("stopping chromium for %s failed", account_id, exc_info=True)
        self._procs.clear()

    async def health(self) -> dict[str, Any]:
        return {"backend": self.name, "ok": True, "processes": len(self._procs)}

    async def acquire(self, account: Account, proxy: ProxyEntry | None) -> Engine:
        from ..environments import build_launch_spec  # noqa: PLC0415 - avoid import cycle

        spec = build_launch_spec(account, self.settings, proxy=proxy, login=False)
        exe = find_chromium(
            self.settings.fingerprint_chromium_path or self.settings.chromium_path,
        )
        port = free_port(self.settings.cdp_port + 1)
        profile_dir = Path(spec.user_data_dir)
        await asyncio.to_thread(profile_dir.mkdir, parents=True, exist_ok=True)
        proc = ChromiumProcess(
            exe, port, profile_dir,
            headless=self.settings.headless,
            proxy=spec.proxy_url or "",
            data_dir=self.settings.data_dir,
            extra_args=[*spec.fingerprint_args, *spec.launch_args],
        )
        ws_url = await proc.start()
        browser = await CDPSession.connect(ws_url)
        self._procs[account.id] = proc
        log.info("local-fp engine up for %s (port=%s)", account.id, port)
        return Engine(
            account_id=account.id,
            backend=self.name,
            port=port,
            browser=browser,
            context_id=None,
            owned=True,
            ws_url=ws_url,
        )

    async def release(self, engine: Engine) -> None:
        proc = self._procs.pop(engine.account_id, None)
        if proc is not None:
            await proc.stop()
        try:
            await engine.browser.close()
        except Exception:  # noqa: BLE001 - closing a dead socket must not raise
            log.debug("chromium socket already closed", exc_info=True)

    async def reconnect(self, engine: Engine) -> Engine:
        proc = self._procs.get(engine.account_id)
        if proc is None:
            return engine
        ws_url = await proc.browser_ws_url()
        if not ws_url:
            ws_url = await proc.start()
        engine.browser = await CDPSession.connect(ws_url)
        return engine
