"""Ant Browser backend: one Ant profile (and Chromium) per account.

Every account gets its own Ant profile, so its cookies, fingerprint arguments and
proxy live in a directory Ant owns. Ant launches the browser; we connect to that
profile's own DevTools port.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from ....accounts.model import Account
from ....accounts.proxies import ProxyEntry
from ....config import Settings
from ..ant_client import AntClient, AntClientError
from ..cdp import CDPSession
from .base import BrowserBackend, Engine

log = logging.getLogger(__name__)


class AntBackend(BrowserBackend):
    name = "ant"

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.client = AntClient(
            settings.ant_api_url,
            api_key=settings.ant_api_key,
            header=settings.ant_api_header,
            ready_timeout=settings.ant_ready_timeout,
        )
        self._engines: dict[str, Engine] = {}
        self._starting: set[str] = set()
        self._ports: set[int] = set()

    async def startup(self) -> None:
        try:
            info = await self.client.wait_ready(timeout=min(self.settings.ant_ready_timeout, 15))
        except AntClientError as exc:
            # A gateway that starts before Ant is still useful: every request then
            # fails with a clear 502 instead of the whole service refusing to boot.
            log.warning("ant browser API not ready yet: %s", exc)
            return
        log.info("ant backend ready: %s", info.get("version") or info.get("ok"))

    async def shutdown(self) -> None:
        for engine in list(self._engines.values()):
            await self.release(engine)

    async def health(self) -> dict[str, Any]:
        try:
            info = await self.client.health()
        except AntClientError as exc:
            return {"backend": self.name, "ok": False, "error": str(exc),
                    "profiles": len(self._engines)}
        return {"backend": self.name, "ok": bool(info), "profiles": len(self._engines),
                "version": info.get("version")}

    def ready(self) -> bool:
        return True

    async def acquire(self, account: Account, proxy: ProxyEntry | None) -> Engine:
        """Start a stopped account profile and give the caller ownership of its engine."""
        if account.id in self._starting or account.id in self._engines:
            message = "ant profile already has an owner for this account"
            raise AntClientError(message)
        self._starting.add(account.id)
        try:
            engine = await self._acquire(account, proxy)
            self._engines[account.id] = engine
            return engine
        finally:
            self._starting.remove(account.id)

    async def _acquire(self, account: Account, proxy: ProxyEntry | None) -> Engine:
        from ..environments import build_launch_spec  # noqa: PLC0415 - avoid import cycle

        spec = build_launch_spec(account, self.settings, proxy=proxy, login=False)
        profile = await self.client.ensure_profile(
            name=spec.profile_name,
            user_data_dir=spec.user_data_dir,
            fingerprint_args=spec.fingerprint_args,
            launch_args=spec.launch_args,
            proxy_url=spec.proxy_url,
            core_id=self.settings.ant_core_id,
            require_stopped=True,
        )
        profile_id = str(profile.get("profileId") or "")
        if not profile_id:
            message = "ant profile has no profileId"
            raise AntClientError(message)
        await self.client.require_stopped(profile_id)
        port = await self._launch(profile_id)
        if port in self._ports:
            message = "ant returned a debugPort already owned by a different profile"
            raise AntClientError(message)
        self._ports.add(port)
        try:
            await self.client.verify_profile_port(profile_id, port)
            ws_url = await self.client.wait_devtools(port)
            browser = await CDPSession.connect(ws_url)
        except BaseException:
            self._ports.remove(port)
            await self._stop(profile_id, port)
            raise
        log.info("ant engine up for %s (profile=%s port=%s)", account.id, profile_id, port)
        return Engine(
            account_id=account.id,
            backend=self.name,
            port=port,
            cdp_host=self.client.cdp_authority(port).rsplit(":", 1)[0],
            browser=browser,
            context_id=None,
            profile_id=profile_id,
            owned=True,
            ws_url=ws_url,
        )

    async def _launch(self, profile_id: str) -> int:
        launch = asyncio.create_task(self.client.launch(profile_id))
        try:
            result = await asyncio.shield(launch)
        except asyncio.CancelledError:
            # Ant's HTTP launch may complete after the caller is cancelled.
            try:
                result = await launch
            except AntClientError:
                log.debug("cancelled ant launch did not return a runtime", exc_info=True)
            else:
                port = result["debugPort"]
                if port not in self._ports:
                    await self._stop(profile_id, port)
            raise
        return result["debugPort"]

    async def _stop(self, profile_id: str, port: int, ws_url: str = "") -> None:
        try:
            await self.client.verify_profile_port(profile_id, port)
            if ws_url and await self.client.wait_devtools(port, timeout=0) != ws_url:
                message = "ant profile browser identity changed; refusing to stop it"
                raise AntClientError(message)
            await self.client.runtime_stop(profile_id)
        except AntClientError as exc:
            log.warning("stopping ant profile %s failed: %s", profile_id, exc)

    async def release(self, engine: Engine) -> None:
        account_id = engine.account_id
        if self._engines.get(account_id) is not engine or not engine.profile_id:
            return
        self._engines.pop(account_id)
        self._starting.add(account_id)
        try:
            await self._stop(engine.profile_id, engine.port, engine.ws_url)
        finally:
            self._starting.remove(account_id)
            self._ports.remove(engine.port)
            try:
                await engine.browser.close()
            except Exception:  # noqa: BLE001 - closing a dead socket must not raise
                log.debug("ant browser socket already closed", exc_info=True)

    async def reconnect(self, engine: Engine) -> Engine:
        if self._engines.get(engine.account_id) is not engine or not engine.profile_id:
            message = "ant engine no longer owns this profile"
            raise AntClientError(message)
        await self.client.verify_profile_port(engine.profile_id, engine.port)
        ws_url = await self.client.wait_devtools(engine.port)
        if ws_url != engine.ws_url:
            message = "ant profile browser identity changed; refusing to reconnect"
            raise AntClientError(message)
        engine.browser = await CDPSession.connect(ws_url)
        return engine
