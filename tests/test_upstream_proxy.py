"""Egress wiring: an account's proxy reaches httpx and the driver refuses to leak."""

from __future__ import annotations

import httpx
import pytest
from pydantic import ValidationError

from muse2api.accounts.model import Account
from muse2api.accounts.proxies import JsonProxyStore, ProxyEntry, ProxyPool
from muse2api.config import Settings
from muse2api.drivers.browser.driver import BrowserDriver
from muse2api.errors import ProxyUnavailable
from muse2api.upstream import muse


class _Captured:
    def __init__(self) -> None:
        self.calls: list[dict] = []


@pytest.fixture
def captured(monkeypatch) -> _Captured:
    """Replace ``httpx.AsyncClient`` inside muse.py with a transport-bound recorder."""
    seen = _Captured()
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        seen.calls.append({"url": str(request.url)})
        return httpx.Response(200, json={"status": "assigned"})

    def factory(**kwargs) -> httpx.AsyncClient:
        seen.calls.append(
            {"proxy": kwargs.get("proxy"), "trust_env": kwargs.get("trust_env")},
        )
        return real_client(
            transport=httpx.MockTransport(handler),
            timeout=kwargs.get("timeout", 15.0),
            headers=kwargs.get("headers"),
            trust_env=kwargs.get("trust_env", True),
        )

    monkeypatch.setattr(muse.httpx, "AsyncClient", factory)
    return seen


async def test_renew_session_uses_the_account_proxy(captured):
    info = await muse.renew_session({"hatch_sess": "s"}, proxy="socks5://u:p@1.2.3.4:1080")
    assert info.ok is True
    assert captured.calls[0] == {"proxy": "socks5://u:p@1.2.3.4:1080", "trust_env": False}
    assert captured.calls[1]["url"] == muse.SESSION_API


async def test_renew_session_without_proxy_keeps_trust_env(captured):
    await muse.renew_session({"hatch_sess": "s"})
    assert captured.calls[0] == {"proxy": None, "trust_env": True}


async def _driver_with_pool(tmp_path, *, proxies: int = 1, **settings_kw) -> BrowserDriver:
    settings = Settings(
        driver="browser",
        data_dir=tmp_path,
        proxy_pool_enabled=settings_kw.pop("proxy_pool_enabled", True),
        **settings_kw,
    )
    driver = BrowserDriver(settings)
    pool = ProxyPool(JsonProxyStore(settings.proxies_file))
    await pool.load()
    for i in range(proxies):
        await pool.add(ProxyEntry(host=f"10.0.0.{i + 1}", port=8080))
    driver.attach_proxy_pool(pool)
    return driver


async def test_egress_proxy_returns_bound_proxy_url(tmp_path):
    driver = await _driver_with_pool(tmp_path)
    pool = driver._proxies
    assert pool is not None
    await pool.assign("acc_a")
    account = Account(id="acc_a")
    assert driver.egress_proxy(account) == "http://10.0.0.1:8080"


async def test_egress_proxy_fails_closed_without_binding(tmp_path):
    driver = await _driver_with_pool(tmp_path)
    with pytest.raises(ProxyUnavailable):
        driver.egress_proxy(Account(id="acc_unbound"))


async def test_egress_proxy_allows_legacy_when_pool_is_empty(tmp_path):
    driver = await _driver_with_pool(tmp_path, proxies=0)
    assert driver.egress_proxy(Account(id="acc_a")) is None


async def test_egress_proxy_honours_explicit_direct_opt_in(tmp_path):
    driver = await _driver_with_pool(tmp_path, allow_direct_egress=True)
    assert driver.egress_proxy(Account(id="acc_unbound")) is None


async def test_egress_proxy_disabled_pool_returns_none(tmp_path):
    driver = await _driver_with_pool(tmp_path, proxy_pool_enabled=False)
    assert driver.egress_proxy(Account(id="acc_a")) is None


async def test_local_backend_refuses_bound_account(tmp_path):
    driver = await _driver_with_pool(tmp_path)
    pool = driver._proxies
    assert pool is not None
    await pool.assign("acc_a")
    with pytest.raises(ProxyUnavailable, match="local"):
        driver._require_isolated_egress(Account(id="acc_a"))


async def test_local_backend_allows_unbound_account(tmp_path):
    driver = await _driver_with_pool(tmp_path)
    driver._require_isolated_egress(Account(id="acc_a"))


async def test_isolated_backend_accepts_bound_account(tmp_path):
    driver = await _driver_with_pool(tmp_path, browser_backend="local-fp")
    pool = driver._proxies
    assert pool is not None
    await pool.assign("acc_a")
    driver._require_isolated_egress(Account(id="acc_a"))


async def test_strict_binding_refuses_unbound_account(tmp_path):
    driver = await _driver_with_pool(tmp_path, proxy_require_binding=True, browser_backend="ant")
    with pytest.raises(ProxyUnavailable, match="REQUIRE_BINDING"):
        driver._require_isolated_egress(Account(id="acc_a"))


async def test_strict_binding_refuses_direct_call_even_with_empty_pool(tmp_path):
    driver = await _driver_with_pool(tmp_path, proxies=0, proxy_require_binding=True,
                                     browser_backend="ant")
    with pytest.raises(ProxyUnavailable):
        driver.egress_proxy(Account(id="acc_a"))


@pytest.mark.parametrize("overrides", [
    {"allow_direct_egress": True}, {"proxy_pool_enabled": False},
    {"browser_backend": "local"}, {"driver": "http"},
])
def test_strict_binding_rejects_contradictory_settings(overrides):
    options = {"driver": "browser", "browser_backend": "ant", "proxy_require_binding": True}
    with pytest.raises(ValidationError, match="strict proxy binding"):
        Settings(**(options | overrides))


async def test_proxy_revision_requires_a_new_authorization(tmp_path):
    driver = await _driver_with_pool(tmp_path, proxy_require_binding=True, browser_backend="ant")
    pool = driver._proxies
    proxy = await pool.assign("acc_a")
    account = Account(id="acc_a", session_proxy_route=proxy.route)
    assert driver.egress_proxy(account) == "http://10.0.0.1:8080"
    await pool.update(proxy.id, port=8081)
    with pytest.raises(ProxyUnavailable, match="authorize"):
        driver.egress_proxy(account)
