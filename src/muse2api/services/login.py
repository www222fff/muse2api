"""Manage interactive authorization in an account's own Ant Browser profile."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import os
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..accounts.model import Account, AccountStatus
from ..accounts.pool import AccountPool
from ..accounts.proxies import ProxyEntry, ProxyPool
from ..config import Settings
from ..drivers.browser.backends.ant import AntBackend
from ..drivers.browser.backends.base import Engine
from ..drivers.browser.cdp import CDPSession
from ..drivers.browser.egress import verify_browser_exit
from ..errors import AccountConflict, InvalidRequest, NotFound, ProxyUnavailable
from ..upstream import muse

log = logging.getLogger(__name__)

QUEUED = "queued"
RUNNING = "running"
AWAITING_HUMAN = "awaiting_human"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"


def _write_screenshot(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(data)
            file.close()
            os.replace(temporary, path)
        finally:
            file.close()
            temporary.unlink(missing_ok=True)


@dataclass
class LoginTask:
    id: str
    account_id: str
    mode: str
    state: str = QUEUED
    step: str = "queued"
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    started_at: float = 0.0
    finished_at: float = 0.0
    error: str | None = None
    screenshot_path: str | None = None
    screenshot_at: float = 0.0
    cookies_found: int = 0
    notes: list[str] = field(default_factory=list)

    def touch(self, state: str | None = None, step: str | None = None) -> None:
        if state is not None:
            self.state = state
        if step is not None:
            self.step = step
        self.updated_at = time.time()

    def note(self, text: str) -> None:
        self.notes.append(text)
        del self.notes[:-40]
        self.updated_at = time.time()

    @property
    def finished(self) -> bool:
        return self.state in (DONE, FAILED, CANCELLED)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id, "account_id": self.account_id, "mode": self.mode,
            "state": self.state, "step": self.step,
            "created_at": self.created_at, "updated_at": self.updated_at,
            "started_at": self.started_at, "finished_at": self.finished_at,
            "error": self.error, "cookies_found": self.cookies_found,
            "has_screenshot": self.state == AWAITING_HUMAN and bool(self.screenshot_path),
            "screenshot_at": self.screenshot_at, "notes": list(self.notes),
        }


class _Page:
    def __init__(self, engine: Engine, session: CDPSession, target_id: str) -> None:
        self.engine = engine
        self.session = session
        self.target_id = target_id

    @classmethod
    async def open(cls, engine: Engine) -> _Page:
        target = await engine.browser.send(
            "Target.createTarget", {"url": "about:blank", "newWindow": True},
        )
        target_id = str(target["targetId"])
        authority = urlsplit(engine.ws_url).netloc
        session = None
        try:
            session = await CDPSession.connect(f"ws://{authority}/devtools/page/{target_id}")
            await session.send("Page.enable")
            await session.send("Network.enable")
            return cls(engine, session, target_id)
        except BaseException:
            if session is not None:
                await session.close()
            with contextlib.suppress(Exception):
                await engine.browser.send("Target.closeTarget", {"targetId": target_id})
            raise

    async def session_cookies(self) -> list[dict[str, Any]]:
        res = await self.session.send("Network.getCookies", {
            "urls": ["https://muse.ai/", "https://hatch.ai/"],
        })
        return [
            cookie for cookie in res.get("cookies", [])
            if str(cookie.get("domain", "")).lstrip(".").lower() in ("muse.ai", "hatch.ai")
            and cookie.get("name") in (*muse.SESSION_COOKIES, *muse.OPTIONAL_SESSION_COOKIES)
        ]

    async def start(self, url: str, *, fresh: bool) -> None:
        if fresh:
            for cookie in await self.session_cookies():
                await self.session.send("Network.deleteCookies", {
                    "name": cookie["name"], "domain": cookie["domain"],
                    "path": cookie.get("path", "/"),
                })
        result = await self.session.send("Page.navigate", {"url": url})
        if result.get("errorText"):
            raise InvalidRequest("login page could not be opened", code="login_page_unavailable")

    async def screenshot(self, path: Path) -> bool:
        try:
            res = await self.session.send("Page.captureScreenshot", {"format": "png"})
            data = base64.b64decode(res.get("data") or "", validate=True)
            if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                return False
            _write_screenshot(path, data)
            return True
        except Exception as exc:  # noqa: BLE001 - a screenshot is optional diagnostics
            log.debug("login screenshot unavailable (%s)", type(exc).__name__)
            return False

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self.engine.browser.send("Target.closeTarget", {"targetId": self.target_id})
        await self.session.close()


class LoginService:
    """Queue at most one interactive authorization per account."""

    def __init__(self, settings: Settings, accounts: AccountPool, proxies: ProxyPool,
                 backend: AntBackend | None = None,
                 release_account: Callable[[Account], Awaitable[None]] | None = None) -> None:
        self.settings = settings
        self.accounts = accounts
        self.proxies = proxies
        self.backend = backend or AntBackend(settings)
        self._release_account = release_account
        self._tasks: dict[str, LoginTask] = {}
        self._runs: dict[str, asyncio.Task[None]] = {}
        self._active: dict[str, str] = {}
        self._sem = asyncio.Semaphore(max(1, settings.login_concurrency))
        self._lock = asyncio.Lock()
        self._stopping = False

    @property
    def shots_dir(self) -> Path:
        return Path(self.settings.data_dir) / "login_shots"

    def get(self, task_id: str) -> LoginTask:
        task = self._tasks.get(task_id)
        if task is None:
            raise NotFound("login task not found")
        return task

    def all(self) -> list[LoginTask]:
        return sorted(self._tasks.values(), key=lambda t: t.created_at, reverse=True)

    async def dispatch(self, account_id: str, *, mode: str = "manual") -> LoginTask:
        account = self.accounts.get(account_id)
        if account is None:
            raise NotFound("account not found")
        if self.settings.browser_backend != "ant":
            raise InvalidRequest("login tasks require the Ant Browser backend",
                                 code="login_requires_ant")
        if mode != "manual":
            raise InvalidRequest("complete authorization in the account's browser",
                                 code="interactive_login_required")
        if not self.settings.proxy_pool_enabled:
            raise ProxyUnavailable("login requires an enabled proxy pool")
        async with self._lock:
            if self._stopping or account_id in self._active:
                raise AccountConflict("the account cannot start another login task")
            route = self.proxies.resolve(account_id).route
            task = LoginTask(id=f"login_{uuid.uuid4().hex[:12]}", account_id=account_id, mode=mode)
            async with self.accounts.maintain(account.id) as stored:
                stored.login_state = QUEUED
                stored.login_error = None
                await self.accounts.upsert(stored)
            self._tasks[task.id] = task
            self._active[account_id] = task.id
            self._runs[task.id] = asyncio.create_task(self._run(task, account, route))
        return task

    async def cancel(self, task_id: str) -> LoginTask:
        task = self.get(task_id)
        if (run := self._runs.get(task_id)) is not None:
            run.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await run
        async with self._lock:
            if not task.finished:
                task.touch(CANCELLED, CANCELLED)
                task.finished_at = time.time()
                if (account := self.accounts.get(task.account_id)) is not None:
                    await self._persist_state(account, CANCELLED)
                self._remove_run(task)
        return task

    async def shutdown(self) -> None:
        async with self._lock:
            self._stopping = True
        await asyncio.gather(*(self.cancel(task_id) for task_id in list(self._runs)))

    async def recover(self) -> None:
        self._stopping = False
        for account in self.accounts.all():
            if account.login_state in (QUEUED, RUNNING, AWAITING_HUMAN):
                await self._persist_state(account, CANCELLED)
        for screenshot in self.shots_dir.glob("login_*.png"):
            screenshot.unlink(missing_ok=True)

    async def forget(self, account: Account) -> None:
        if task_id := self._active.get(account.id):
            await self.cancel(task_id)
        if profile_id := account.ant_profile_id:
            with contextlib.suppress(Exception):
                await self.backend.client.delete_profile(profile_id)

    def _remove_run(self, task: LoginTask) -> None:
        self._runs.pop(task.id, None)
        if self._active.get(task.account_id) == task.id:
            del self._active[task.account_id]

    async def _run(self, task: LoginTask, account: Account, route: tuple[str, str]) -> None:
        try:
            async with self._sem:
                task.started_at = time.time()
                task.touch(RUNNING, "launching")
                await self._persist_state(account, RUNNING)
                await asyncio.wait_for(
                    self._flow(task, account, route), timeout=self.settings.login_timeout,
                )
        except asyncio.CancelledError:
            task.touch(CANCELLED, CANCELLED)
            await self._persist_state(account, CANCELLED)
            raise
        except Exception as exc:  # noqa: BLE001 - expose only stable diagnostic codes
            if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
                task.error = "login_timeout"
            elif isinstance(exc, ProxyUnavailable):
                task.error = "proxy_unavailable"
            elif isinstance(exc, InvalidRequest):
                task.error = exc.code
            else:
                task.error = "login_unavailable"
            log.warning("login %s for %s failed (%s)", task.id, account.id, task.error)
            await self._persist_state(account, FAILED, task.error)
            task.touch(FAILED, FAILED)
        else:
            task.touch(DONE, DONE)
        finally:
            task.finished_at = time.time()
            self._remove_run(task)
            task.screenshot_path = None
            with contextlib.suppress(OSError):
                (self.shots_dir / f"{task.id}.png").unlink(missing_ok=True)

    def _resolve_route(self, account_id: str, route: tuple[str, str]) -> ProxyEntry:
        proxy = self.proxies.resolve(account_id)
        if proxy.route != route:
            raise ProxyUnavailable("proxy changed during the login task")
        return proxy

    async def _flow(self, task: LoginTask, account: Account, route: tuple[str, str]) -> None:
        if self._release_account is not None:
            await self._release_account(account)
        proxy = self._resolve_route(account.id, route)
        engine = await self.backend.acquire(account, proxy)
        page = None
        try:
            if self.settings.proxy_require_binding:
                await verify_browser_exit(engine, self.settings.ip_echo_url, proxy.exit_ip)
            self._resolve_route(account.id, route)
            page = await _Page.open(engine)
            login_url = f"{self.settings.site_url.rstrip('/')}/login"
            await page.start(login_url, fresh=account.session_proxy_route != route)
            task.touch(AWAITING_HUMAN, AWAITING_HUMAN)
            await self._persist_state(account, AWAITING_HUMAN)
            screenshot = self.shots_dir / f"{task.id}.png"
            while True:
                self._resolve_route(account.id, route)
                if not task.screenshot_path and await page.screenshot(screenshot):
                    task.screenshot_path, task.screenshot_at = str(screenshot), time.time()
                records = await page.session_cookies()
                cookies = {item["name"]: item["value"] for item in records}
                task.cookies_found = len(cookies)
                if all(cookies.get(name) for name in muse.SESSION_COOKIES):
                    break
                await asyncio.sleep(2)

            task.touch(RUNNING, "verifying")
            current = self._resolve_route(account.id, route)
            info = await muse.renew_session(cookies, proxy=current.url, wake_vm=False)
            if not info.ok:
                raise InvalidRequest("the upstream session is unavailable", code="session_rejected")
            refreshed = {**cookies, **info.cookies}
            expiries = {item["name"]: item.get("expires", 0) for item in records}
            expiries.update(info.cookie_expires)
            async with self.accounts.maintain(account.id, idle=False) as stored:
                current = self._resolve_route(account.id, route)
                stored.ant_profile_id = engine.profile_id
                stored.cookies = refreshed
                stored.cookie_expires = {
                    key: int(expiries[key]) for key in refreshed if (expiries.get(key) or 0) > 0
                }
                stored.status = AccountStatus.ACTIVE
                stored.cooldown_until = 0
                stored.last_error = None
                stored.login_state = "active"
                stored.login_error = None
                stored.login_at = time.time()
                stored.exit_ip = current.exit_ip
                stored.session_proxy_route = route
                await self.accounts.upsert(stored)
        finally:
            try:
                if page is not None:
                    with contextlib.suppress(Exception):
                        await page.close()
            finally:
                await self.backend.release(engine)

    async def _persist_state(self, account: Account, state: str, error: str | None = None) -> None:
        with contextlib.suppress(NotFound):
            async with self.accounts.maintain(account.id, idle=False) as stored:
                stored.login_state = state
                stored.login_error = error
                if state == FAILED and not stored.cookies:
                    stored.status = AccountStatus.INVALID
                await self.accounts.upsert(stored)
