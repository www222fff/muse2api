"""Proxy pool semantics: one proxy per account, no direct fallback."""

from __future__ import annotations

import httpx
import pytest

from muse2api.accounts.model import Account
from muse2api.accounts.proxies import JsonProxyStore, ProxyEntry, ProxyPool
from muse2api.errors import ProxyConflict, ProxyNotFound, ProxyPoolExhausted, ProxyUnavailable


def entry(host: str, port: int = 8080, **kw) -> ProxyEntry:
    return ProxyEntry(host=host, port=port, **kw)


async def make_pool(tmp_path, **kw) -> ProxyPool:
    pool = ProxyPool(JsonProxyStore(tmp_path / "proxies.json"), **kw)
    await pool.load()
    return pool


async def test_add_get_and_url_dedupe(tmp_path):
    pool = await make_pool(tmp_path)
    first = await pool.add(entry("10.0.0.1", username="u", password="p"))
    again = await pool.add(entry("10.0.0.1", username="u", password="p"))
    assert first.id == again.id
    assert len(pool.all()) == 1
    assert first.url == "http://u:p@10.0.0.1:8080"


async def test_assign_is_exclusive_and_priority_ordered(tmp_path):
    pool = await make_pool(tmp_path)
    await pool.add(entry("10.0.0.2", priority=50))
    await pool.add(entry("10.0.0.1", priority=10))
    a = await pool.assign("acc_a")
    b = await pool.assign("acc_b")
    assert a.host == "10.0.0.1"
    assert b.host == "10.0.0.2"
    with pytest.raises(ProxyPoolExhausted):
        await pool.assign("acc_c")


async def test_assign_is_idempotent(tmp_path):
    pool = await make_pool(tmp_path)
    await pool.add(entry("10.0.0.1"))
    first = await pool.assign("acc_a")
    again = await pool.assign("acc_a")
    assert first.id == again.id
    assert pool.bound_proxy_id("acc_a") == first.id


async def test_resolve_raises_instead_of_returning_none(tmp_path):
    pool = await make_pool(tmp_path)
    with pytest.raises(ProxyUnavailable):
        pool.resolve("acc_a")
    await pool.add(entry("10.0.0.1"))
    with pytest.raises(ProxyUnavailable):
        pool.resolve("acc_a")  # pool has proxies but this account is unbound
    await pool.assign("acc_a")
    assert pool.resolve("acc_a").host == "10.0.0.1"


async def test_disabled_proxy_is_unavailable(tmp_path):
    pool = await make_pool(tmp_path)
    px = await pool.add(entry("10.0.0.1"))
    await pool.bind("acc_a", px.id)
    await pool.update(px.id, enabled=False)
    with pytest.raises(ProxyUnavailable):
        pool.resolve("acc_a")


async def test_unhealthy_proxy_blocks_the_account(tmp_path):
    pool = await make_pool(tmp_path)
    px = await pool.add(entry("10.0.0.1"))
    await pool.bind("acc_a", px.id)
    px.is_healthy = False
    px.last_error = "connect timeout"
    with pytest.raises(ProxyUnavailable, match="unhealthy"):
        pool.resolve("acc_a")
    assert pool.resolve_optional("acc_a") is None


async def test_assign_skips_unhealthy_proxies(tmp_path):
    pool = await make_pool(tmp_path)
    bad = await pool.add(entry("10.0.0.1", priority=1))
    await pool.add(entry("10.0.0.2", priority=99))
    bad.is_healthy = False
    picked = await pool.assign("acc_a")
    assert picked.host == "10.0.0.2"


async def test_max_accounts_conflict(tmp_path):
    pool = await make_pool(tmp_path)
    px = await pool.add(entry("10.0.0.1"))
    await pool.bind("acc_a", px.id)
    with pytest.raises(ProxyConflict):
        await pool.bind("acc_b", px.id)


async def test_max_accounts_allows_sharing_when_configured(tmp_path):
    pool = await make_pool(tmp_path)
    px = await pool.add(entry("10.0.0.1", max_accounts=2))
    await pool.bind("acc_a", px.id)
    await pool.bind("acc_b", px.id)
    assert pool.accounts_on(px.id) == ["acc_a", "acc_b"]
    with pytest.raises(ProxyConflict):
        await pool.bind("acc_c", px.id)


async def test_unbind_and_rebind(tmp_path):
    pool = await make_pool(tmp_path)
    one = await pool.add(entry("10.0.0.1"))
    two = await pool.add(entry("10.0.0.2"))
    await pool.bind("acc_a", one.id)
    assert await pool.unbind("acc_a") == one.id
    await pool.bind("acc_a", two.id)
    assert pool.resolve("acc_a").host == "10.0.0.2"


async def test_remove_refuses_while_bound(tmp_path):
    pool = await make_pool(tmp_path)
    px = await pool.add(entry("10.0.0.1"))
    await pool.bind("acc_a", px.id)
    with pytest.raises(ProxyConflict):
        await pool.remove(px.id)
    unbound = await pool.remove(px.id, force=True)
    assert unbound == ["acc_a"]
    assert pool.all() == []
    assert pool.bound_proxy_id("acc_a") is None


async def test_remove_unknown_raises_not_found(tmp_path):
    pool = await make_pool(tmp_path)
    with pytest.raises(ProxyNotFound):
        await pool.remove("px_missing")


async def test_update_rejects_unknown_fields(tmp_path):
    pool = await make_pool(tmp_path)
    px = await pool.add(entry("10.0.0.1"))
    with pytest.raises(ValueError, match="unsupported"):
        await pool.update(px.id, port=1, nonsense=1)


async def test_persistence_roundtrip(tmp_path):
    pool = await make_pool(tmp_path)
    px = await pool.add(entry("10.0.0.1", username="u", password="secret", tags=["hk"]))
    await pool.bind("acc_a", px.id)
    reloaded = await make_pool(tmp_path)
    assert [e.host for e in reloaded.all()] == ["10.0.0.1"]
    assert reloaded.bound_proxy_id("acc_a") == px.id
    assert reloaded.resolve("acc_a").password == "secret"
    assert reloaded.all()[0].tags == ["hk"]


async def test_reconcile_adopts_account_projection(tmp_path):
    pool = await make_pool(tmp_path)
    px = await pool.add(entry("10.0.0.1"))
    account = Account(id="acc_a", proxy_id=px.id)
    await pool.reconcile([account])
    assert pool.bound_proxy_id("acc_a") == px.id
    # An unknown proxy id is ignored instead of creating a dangling binding.
    await pool.reconcile([Account(id="acc_b", proxy_id="px_gone")])
    assert pool.bound_proxy_id("acc_b") is None


async def test_public_view_masks_password(tmp_path):
    pool = await make_pool(tmp_path)
    px = await pool.add(entry("10.0.0.1", username="u", password="secret"))
    await pool.bind("acc_a", px.id)
    view = pool.public_pool()[0]
    assert view["password"] == "***"
    assert view["has_auth"] is True
    assert view["url"] == "http://10.0.0.1:8080"
    assert view["account_ids"] == ["acc_a"]
    assert "secret" not in str(view)


async def test_stats(tmp_path):
    pool = await make_pool(tmp_path)
    await pool.add(entry("10.0.0.1"))
    await pool.add(entry("10.0.0.2"))
    await pool.bind("acc_a", pool.all()[0].id)
    stats = pool.stats()
    assert stats == {"total": 2, "healthy": 2, "unhealthy": 0, "bound_accounts": 1, "free": 1}


def _patch_client(pool: ProxyPool, monkeypatch, handler) -> None:
    def factory(_entry: ProxyEntry) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)

    monkeypatch.setattr(pool, "_client", factory)


async def test_health_check_marks_ok(tmp_path, monkeypatch):
    pool = await make_pool(tmp_path)
    px = await pool.add(entry("10.0.0.1"))

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(204)

    _patch_client(pool, monkeypatch, handler)
    await pool.check_one(px)
    assert px.is_healthy is True
    assert px.last_error is None
    assert px.latency_ms is not None
    assert px.last_check_at > 0


async def test_health_check_auth_failure_is_explicit(tmp_path, monkeypatch):
    pool = await make_pool(tmp_path)
    px = await pool.add(entry("10.0.0.1"))

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(407)

    _patch_client(pool, monkeypatch, handler)
    await pool.check_one(px)
    assert px.is_healthy is False
    assert "authentication" in (px.last_error or "")


async def test_health_check_transport_error(tmp_path, monkeypatch):
    pool = await make_pool(tmp_path)
    px = await pool.add(entry("10.0.0.1"))

    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("boom")

    _patch_client(pool, monkeypatch, handler)
    await pool.check_one(px)
    assert px.is_healthy is False
    assert "ConnectTimeout" in (px.last_error or "")


async def test_health_check_does_not_raise_on_5xx(tmp_path, monkeypatch):
    pool = await make_pool(tmp_path)
    px = await pool.add(entry("10.0.0.1"))

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    _patch_client(pool, monkeypatch, handler)
    await pool.check_one(px)
    assert px.is_healthy is False


async def test_probe_exit_ip(tmp_path, monkeypatch):
    pool = await make_pool(tmp_path)
    px = await pool.add(entry("10.0.0.1"))

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ip": "203.0.113.7"})

    _patch_client(pool, monkeypatch, handler)
    assert await pool.probe_exit_ip(px) == "203.0.113.7"


async def test_probe_exit_ip_failure_is_none(tmp_path, monkeypatch):
    pool = await make_pool(tmp_path)
    px = await pool.add(entry("10.0.0.1"))

    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("nope")

    _patch_client(pool, monkeypatch, handler)
    assert await pool.probe_exit_ip(px) is None


async def test_check_all_counts(tmp_path, monkeypatch):
    pool = await make_pool(tmp_path)
    ok = await pool.add(entry("10.0.0.1"))
    bad = await pool.add(entry("10.0.0.2"))

    def factory(target: ProxyEntry) -> httpx.AsyncClient:
        status = 204 if target.host == "10.0.0.1" else 500
        return httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: httpx.Response(status)), trust_env=False,
        )

    monkeypatch.setattr(pool, "_client", factory)
    result = await pool.check()
    assert result == {"checked": 2, "healthy": 1}
    assert ok.is_healthy is True
    assert bad.is_healthy is False


async def test_round_robin_strategy(tmp_path):
    pool = await make_pool(tmp_path, strategy="round_robin")
    one = await pool.add(entry("10.0.0.1"))
    two = await pool.add(entry("10.0.0.2"))
    first = await pool.assign("acc_a")
    second = await pool.assign("acc_b")
    assert {first.id, second.id} == {one.id, two.id}


def test_entry_normalises_scheme():
    assert ProxyEntry(host="1.2.3.4", port=1080, protocol="socks").protocol == "socks5"
    assert ProxyEntry(host="1.2.3.4", port=1080, protocol="bogus").protocol == "http"


async def test_strict_pool_requires_verified_unique_exits(tmp_path, monkeypatch):
    pool = await make_pool(tmp_path, strict=True)
    first = await pool.add(entry("10.0.0.1", max_accounts=2))
    second = await pool.add(entry("10.0.0.2"))
    with pytest.raises(ProxyConflict, match="verified"):
        await pool.bind("acc_a", first.id)

    _patch_client(pool, monkeypatch, lambda _r: httpx.Response(
        200, json={"ip": "::ffff:203.0.113.7"},
    ))
    await pool.check()
    assert first.exit_ip == second.exit_ip == "203.0.113.7"
    await pool.bind("acc_a", first.id)
    with pytest.raises(ProxyConflict):
        await pool.bind("acc_b", first.id)
    with pytest.raises(ProxyConflict, match="exclusive"):
        await pool.bind("acc_b", second.id)


async def test_exit_ip_change_invalidates_route_and_is_persisted(tmp_path, monkeypatch):
    pool = await make_pool(tmp_path, strict=True)
    proxy = await pool.add(entry("10.0.0.1"))
    observed = "203.0.113.1"
    _patch_client(pool, monkeypatch, lambda _r: httpx.Response(200, text=observed))
    await pool.check()
    await pool.bind("acc_a", proxy.id)
    previous = proxy.route
    observed = "203.0.113.8"
    await pool.check()
    assert proxy.route != previous
    await pool.load()
    assert pool.resolve("acc_a").route == proxy.route
    observed = "invalid echo body"
    await pool.check()
    with pytest.raises(ProxyUnavailable, match="could not be verified"):
        pool.resolve("acc_a")
