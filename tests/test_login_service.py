"""Local, controlled authorization and task lifecycle tests."""

from __future__ import annotations

import asyncio
import secrets
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pyotp
import pytest
from fastapi import FastAPI, HTTPException

from muse2api.accounts.model import Account, AccountStatus
from muse2api.accounts.pool import AccountPool
from muse2api.accounts.proxies import JsonProxyStore, ProxyEntry, ProxyPool
from muse2api.accounts.store import JsonAccountStore
from muse2api.config import Settings
from muse2api.drivers.base import SessionInfo
from muse2api.errors import AccountConflict, InvalidRequest, ProxyUnavailable
from muse2api.services import login as login_mod
from muse2api.services.login import AWAITING_HUMAN, CANCELLED, DONE, FAILED, LoginService

PNG_HEADER = b"\x89PNG\r\n\x1a\n"


class FakePage:
    def __init__(self) -> None:
        self.records: list[dict[str, str]] = []
        self.closed = False
        self.opened = asyncio.Event()
        self.fresh = False

    async def start(self, url: str, *, fresh: bool) -> None:
        assert url == "http://test-auth.invalid/login"
        self.fresh = fresh

    async def session_cookies(self) -> list[dict[str, str]]:
        return self.records

    async def screenshot(self, path: Path) -> bool:
        path.parent.mkdir(exist_ok=True)
        await asyncio.to_thread(path.write_bytes, PNG_HEADER)
        self.opened.set()
        return True

    async def close(self) -> None:
        self.closed = True


class FakeAnt:
    def __init__(self) -> None:
        self.engine = SimpleNamespace(profile_id="profile-a")
        self.releases = []

    async def acquire(self, account, proxy):
        return self.engine

    async def release(self, engine) -> None:
        self.releases.append(engine)


@pytest.fixture
async def service(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path, browser_backend="ant", driver="browser",
                        site_url="http://test-auth.invalid", login_timeout=5,
                        login_concurrency=1)
    accounts = AccountPool(JsonAccountStore(settings.accounts_file))
    await accounts.upsert(Account(id="acc_a", status=AccountStatus.PENDING))
    proxies = ProxyPool(JsonProxyStore(settings.proxies_file))
    proxy = await proxies.add(ProxyEntry(host="proxy.test", port=8080))
    await proxies.bind("acc_a", proxy.id)
    page, backend = FakePage(), FakeAnt()

    async def open_page(cls, engine):
        assert engine is backend.engine
        return page

    monkeypatch.setattr(login_mod._Page, "open", classmethod(open_page))
    svc = LoginService(settings, accounts, proxies, backend=backend)
    yield svc, page, backend
    await svc.shutdown()


@pytest.fixture
async def identity_service():
    app = FastAPI()
    totp = pyotp.TOTP("KRUGS4ZANFZSAYJAON2HE2LOM4XWQ3ZF")
    now = int(time.time())
    sessions: set[str] = set()

    @app.post("/login")
    async def login(body: dict[str, str]):
        if body.get("password") != "fixture password" or body.get("otp") != totp.at(now):
            raise HTTPException(401)
        token = secrets.token_urlsafe()
        sessions.add(token)
        return {"token": token}

    @app.post("/session")
    async def verify(body: dict[str, str]):
        if body.get("token") not in sessions:
            raise HTTPException(401)
        return {"ok": True}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test-auth.invalid",
    ) as client:
        yield client, sessions, totp.at(now), totp.at(now - 60)


async def test_interactive_authorization_checks_a_controlled_session(
    service, identity_service, monkeypatch,
):
    svc, page, backend = service
    client, sessions, correct, expired = identity_service

    async def renew(cookies, *, proxy, wake_vm):
        assert proxy == "http://proxy.test:8080"
        assert wake_vm is False
        verified = await client.post("/session", json={"token": cookies["hatch_sess"]})
        return SessionInfo(ok=verified.is_success)

    monkeypatch.setattr(login_mod.muse, "renew_session", renew)
    task = await svc.dispatch("acc_a")
    run = svc._runs[task.id]
    await asyncio.wait_for(page.opened.wait(), timeout=2)
    assert task.state == AWAITING_HUMAN
    assert task.public()["has_screenshot"]
    assert await asyncio.to_thread(Path(task.screenshot_path).read_bytes) == PNG_HEADER
    assert page.fresh

    for password, otp in (("incorrect", correct), ("fixture password", expired),
                          ("fixture password", "invalid")):
        assert (await client.post("/login", json={"password": password, "otp": otp})).status_code == 401

    issued = await client.post("/login", json={"password": "fixture password", "otp": correct})
    token = issued.json()["token"]
    page.records = [{"name": "hatch_sess", "value": token},
                    {"name": "hatch_native_auth_device", "value": "fixture"}]
    await run
    account = svc.accounts.get("acc_a")
    assert task.state == DONE
    assert account.status is AccountStatus.ACTIVE
    assert account.session_proxy_route == svc.proxies.resolve(account.id).route
    assert account.ant_profile_id == "profile-a"
    assert token not in str(task.public())
    assert not task.public()["has_screenshot"]
    assert page.closed and backend.releases == [backend.engine]
    assert not list(svc.shots_dir.glob("*.png"))
    sessions.remove(token)
    assert (await client.post("/session", json={"token": token})).status_code == 401


async def test_duplicate_and_cancellation(service):
    svc, page, backend = service
    task = await svc.dispatch("acc_a")
    await asyncio.wait_for(page.opened.wait(), timeout=2)
    with pytest.raises(AccountConflict):
        await svc.dispatch("acc_a")
    await svc.cancel(task.id)
    assert task.state == CANCELLED
    assert svc.accounts.get("acc_a").login_state == CANCELLED
    assert page.closed and backend.releases == [backend.engine]
    queued = await svc.dispatch("acc_a")
    await svc.cancel(queued.id)
    assert queued.state == CANCELLED
    assert svc.accounts.get("acc_a").login_state == CANCELLED


async def test_recover_stale_login_and_screenshot(service):
    svc, _, _ = service
    account = svc.accounts.get("acc_a")
    account.login_state = AWAITING_HUMAN
    await svc.accounts.upsert(account)
    svc.shots_dir.mkdir()
    path = svc.shots_dir / "login_interrupted.png"
    path.write_bytes(PNG_HEADER)
    await svc.recover()
    assert account.login_state == CANCELLED
    assert not path.exists()


async def test_timeout_cleans_up(service):
    svc, page, backend = service
    svc.settings.login_timeout = 0.05
    task = await svc.dispatch("acc_a")
    await svc._runs[task.id]
    assert task.state == FAILED and task.error == "login_timeout"
    assert svc.accounts.get("acc_a").status is AccountStatus.INVALID
    assert page.closed and backend.releases == [backend.engine]


async def test_bad_session_never_becomes_active(service, monkeypatch):
    svc, page, _ = service
    page.records = [{"name": "hatch_sess", "value": "fixture"},
                    {"name": "hatch_native_auth_device", "value": "fixture"}]

    async def reject(*args, **kwargs):
        return SessionInfo(ok=False)

    monkeypatch.setattr(login_mod.muse, "renew_session", reject)
    task = await svc.dispatch("acc_a")
    await svc._runs[task.id]
    assert task.state == FAILED and task.error == "session_rejected"
    assert svc.accounts.get("acc_a").status is AccountStatus.INVALID


async def test_unbound_and_credential_mode_cannot_enter_queue(service):
    svc, _, _ = service
    with pytest.raises(InvalidRequest) as error:
        await svc.dispatch("acc_a", mode="credentials")
    assert error.value.code == "interactive_login_required"
    await svc.proxies.unbind("acc_a")
    with pytest.raises(ProxyUnavailable):
        await svc.dispatch("acc_a")
    assert svc.all() == []
