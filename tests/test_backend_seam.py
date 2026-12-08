"""The driver's backend seam: one browser endpoint per account, never a shared leak.

These tests replace the backend with a fake and the CDP connector with a recorder, so
they assert the wiring rules (which proxy an engine is started with, when an engine is
released, what the last tab costs) without spawning a browser.
"""

from __future__ import annotations

import pytest

from muse2api.accounts.model import Account
from muse2api.accounts.proxies import JsonProxyStore, ProxyEntry, ProxyPool
from muse2api.config import Settings
from muse2api.drivers.browser import driver as driver_mod
from muse2api.drivers.browser.backends.base import BrowserBackend, Engine
from muse2api.drivers.browser.driver import BrowserDriver
from muse2api.errors import ProxyUnavailable


class _Session:
    def __init__(self) -> None:
        self.closed = False
        self.sent: list[tuple[str, dict | None]] = []

    async def send(self, method: str, params: dict | None = None) -> dict:
        self.sent.append((method, params))
        if method == "Target.createTarget":
            return {"targetId": f"t{len(self.sent)}"}
        return {}

    async def close(self) -> None:
        self.closed = True


class _Backend(BrowserBackend):
    name = "fake"

    def __init__(self, settings: Settings, *, context_id: str | None = None) -> None:
        super().__init__(settings)
        self.context_id = context_id
        self.acquired: list[tuple[str, str | None]] = []
        self.released: list[str] = []
        self.disposed: list[str] = []
        self.sessions: dict[str, _Session] = {}

    async def startup(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def health(self) -> dict:
        return {"backend": self.name, "ok": True}

    async def acquire(self, account: Account, proxy: ProxyEntry | None) -> Engine:
        self.acquired.append((account.id, proxy.url if proxy else None))
        session = self.sessions.setdefault(account.id, _Session())
        return Engine(
            account_id=account.id, backend=self.name,
            port=9100 + len(self.acquired), browser=session,
            context_id=self.context_id, owned=True,
        )

    async def release(self, engine: Engine) -> None:
        self.released.append(engine.account_id)

    async def dispose_context(self, engine: Engine) -> None:
        self.disposed.append(engine.account_id)


async def _setup(
    tmp_path, monkeypatch, *, backend: _Backend | None = None, proxies: int = 1, **settings_kw,
) -> tuple[BrowserDriver, ProxyPool, list[str]]:
    settings_kw.setdefault("browser_backend", "ant")
    settings = Settings(driver="browser", data_dir=tmp_path, **settings_kw)
    pool = ProxyPool(JsonProxyStore(settings.proxies_file))
    await pool.load()
    for i in range(proxies):
        await pool.add(ProxyEntry(host=f"10.0.0.{i + 1}", port=8080))
    driver = BrowserDriver(settings)
    driver._backend = backend or _Backend(settings)
    driver.attach_proxy_pool(pool)

    urls: list[str] = []

    async def connect(url: str) -> _Session:
        urls.append(url)
        return _Session()

    monkeypatch.setattr(driver_mod.CDPSession, "connect", staticmethod(connect))
    return driver, pool, urls


def _account(account_id: str = "acc_a") -> Account:
    return Account(id=account_id, cookies={
        "hatch_sess": "session-value", "hatch_native_auth_device": "device-value",
    })


async def test_each_account_gets_its_own_engine_and_proxy(tmp_path, monkeypatch):
    driver, pool, urls = await _setup(tmp_path, monkeypatch, proxies=2)
    await pool.assign("acc_a")
    await pool.assign("acc_b")

    first = await driver._open_tab(_account("acc_a"))
    second = await driver._open_tab(_account("acc_b"))

    backend = driver._backend
    assert [call[0] for call in backend.acquired] == ["acc_a", "acc_b"]
    assert backend.acquired[0][1] is not None
    assert backend.acquired[0][1] != backend.acquired[1][1]
    assert first.engine is not None and second.engine is not None
    assert first.engine.port != second.engine.port
    assert f":{first.engine.port}/devtools/page/" in urls[0]
    assert f":{second.engine.port}/devtools/page/" in urls[1]


async def test_engine_is_reused_across_tabs(tmp_path, monkeypatch):
    driver, pool, _ = await _setup(tmp_path, monkeypatch)
    await pool.assign("acc_a")

    first = await driver._open_tab(_account())
    second = await driver._open_tab(_account())

    assert first.engine is second.engine
    assert len(driver._backend.acquired) == 1


async def test_unhealthy_bound_proxy_never_starts_a_browser(tmp_path, monkeypatch):
    driver, pool, _ = await _setup(tmp_path, monkeypatch)
    entry = await pool.assign("acc_a")
    await pool.update(entry.id, enabled=False)

    with pytest.raises(ProxyUnavailable):
        await driver._open_tab(_account())
    assert driver._backend.acquired == []


async def test_open_tab_passes_context_only_when_the_backend_has_one(tmp_path, monkeypatch):
    settings = Settings(driver="browser", data_dir=tmp_path, browser_backend="ant")
    contextual = _Backend(settings, context_id="ctx-1")
    driver, pool, _ = await _setup(tmp_path, monkeypatch, backend=contextual, proxies=2)
    await pool.assign("acc_a")
    await pool.assign("acc_b")

    tab = await driver._open_tab(_account())
    session = contextual.sessions["acc_a"]
    create = [params for method, params in session.sent if method == "Target.createTarget"]
    assert create[0] is not None
    assert create[0]["browserContextId"] == "ctx-1"
    assert tab.context_id == "ctx-1"

    flat = _Backend(settings)
    driver._backend = flat
    await driver._open_tab(_account("acc_b"))
    create = [params for method, params in flat.sessions["acc_b"].sent
              if method == "Target.createTarget"]
    assert create[0] is not None
    assert "browserContextId" not in create[0]


async def test_last_tab_disposes_the_context_but_keeps_the_browser(tmp_path, monkeypatch):
    settings = Settings(driver="browser", data_dir=tmp_path, browser_backend="ant")
    contextual = _Backend(settings, context_id="ctx-1")
    driver, pool, _ = await _setup(tmp_path, monkeypatch, backend=contextual)
    await pool.assign("acc_a")
    tab = await driver._open_tab(_account())

    await driver._close_tab(tab)

    assert driver._backend.disposed == ["acc_a"]
    assert driver._backend.released == []
    assert "acc_a" in driver._engines


async def test_discard_session_releases_an_owned_engine(tmp_path, monkeypatch):
    driver, pool, _ = await _setup(tmp_path, monkeypatch)
    await pool.assign("acc_a")
    await driver._open_tab(_account())

    await driver.discard_session(_account())

    assert driver._backend.released == ["acc_a"]
    assert "acc_a" not in driver._engines


async def test_shutdown_releases_every_engine(tmp_path, monkeypatch):
    driver, pool, _ = await _setup(tmp_path, monkeypatch, proxies=2)
    await pool.assign("acc_a")
    await pool.assign("acc_b")
    await driver._open_tab(_account("acc_a"))
    await driver._open_tab(_account("acc_b"))

    await driver.shutdown()

    assert sorted(driver._backend.released) == ["acc_a", "acc_b"]
    assert driver._engines == {}


async def test_health_reports_the_backend(tmp_path, monkeypatch):
    driver, _, _ = await _setup(tmp_path, monkeypatch)
    health = await driver.health()
    assert health["backend"] == "fake"
    assert health["ok"] is True
    assert health["engines"] == 0
