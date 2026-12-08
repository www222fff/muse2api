"""Ant Browser launch API client, exercised against a mock transport."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from muse2api.accounts.model import Account
from muse2api.config import Settings
from muse2api.drivers.browser.ant_client import AntClient, AntClientError
from muse2api.drivers.browser.backends.ant import AntBackend
from muse2api.drivers.browser.cdp import CDPSession


def client(handler, **kw) -> AntClient:
    options = {"transport": httpx.MockTransport(handler), "api_key": "k", **kw}
    return AntClient("http://127.0.0.1:19876", **options)


async def test_health_and_auth_header():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "version": "1.9.8"})

    api = client(handler)
    assert (await api.health())["ok"] is True
    assert seen[0].url.path == "/api/health"
    assert seen[0].headers["X-Ant-Api-Key"] == "k"


async def test_unreachable_raises():
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    api = client(handler)
    with pytest.raises(AntClientError, match="unreachable"):
        await api.health()


async def test_http_error_carries_status():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(405, text="method not allowed")

    api = client(handler)
    with pytest.raises(AntClientError) as info:
        await api.health()
    assert info.value.status == 405
    assert "method not allowed" in info.value.body


async def test_ensure_profile_creates_then_patches():
    calls: list[httpx.Request] = []
    state: dict[str, list[dict[str, object]]] = {"profiles": []}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True, "profiles": state["profiles"]})
        if request.method == "POST":
            payload = request.read().decode()
            profile = {"profileId": "prof-1", "profileName": "muse2api-acc_a", "raw": payload}
            state["profiles"].append(profile)
            return httpx.Response(201, json={"ok": True, "created": True,
                                             "profileId": "prof-1"})
        return httpx.Response(200, json={"ok": True})

    api = client(handler)
    created = await api.ensure_profile(
        name="muse2api-acc_a",
        user_data_dir="/app/data/accounts/acc_a",
        fingerprint_args=["--fingerprint=123"],
        proxy_url="socks5://u:p@1.2.3.4:1080",
        core_id="core-fpchromium-150",
    )
    assert created["profileId"] == "prof-1"
    post = [c for c in calls if c.method == "POST"][0]
    body = post.read().decode()
    # The launch API only accepts the fields nested under "profile".
    assert body.startswith('{"profile":')
    assert '"profileName":"muse2api-acc_a"' in body
    assert '"proxyMode":"local"' in body
    assert '"proxyConfig":"socks5://u:p@1.2.3.4:1080"' in body
    assert '"coreId":"core-fpchromium-150"' in body

    calls.clear()
    again = await api.ensure_profile(name="muse2api-acc_a", user_data_dir="/x")
    assert again["profileId"] == "prof-1"
    assert [c.method for c in calls] == ["GET", "PATCH"]
    assert calls[1].url.path == "/api/profiles/prof-1"
    assert calls[1].read().decode().startswith('{"profile":')


async def test_ensure_profile_without_proxy_clears_mode():
    bodies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        bodies.append(request.read().decode())
        return httpx.Response(201, json={"profileId": "prof-2"})

    api = client(handler)
    await api.ensure_profile(name="muse2api-acc_b", user_data_dir="/y")
    assert "proxyMode" not in bodies[0]
    assert "proxyConfig" not in bodies[0]
    assert "coreId" not in bodies[0]


async def test_update_profile_falls_back_to_flat_body():
    bodies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read().decode()
        bodies.append(body)
        if body.startswith('{"profile":'):
            return httpx.Response(400, json={"error": "invalid request body", "ok": False})
        return httpx.Response(200, json={"ok": True})

    api = client(handler)
    await api.update_profile("prof-9", {"profileName": "x"})
    assert len(bodies) == 2
    assert bodies[1] == '{"profileName":"x"}'


async def test_launch_returns_debug_port():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/launch"
        body = request.read().decode()
        assert '"profileId":"prof-1"' in body
        return httpx.Response(200, json={
            "ok": True, "profileId": "prof-1", "debugPort": 9333,
            "cdpUrl": "http://127.0.0.1:19876", "pid": 42,
        })

    api = client(handler)
    data = await api.launch("prof-1")
    assert data["debugPort"] == 9333
    assert api.page_ws_url(9333, "AAA") == "ws://127.0.0.1:9333/devtools/page/AAA"


def test_cdp_relay_keeps_profile_port():
    api = AntClient("http://192.0.2.10:19877")
    assert api.page_ws_url(9333, "AAA") == "ws://192.0.2.10:9333/devtools/page/AAA"
    assert api.rewrite_cdp_url("ws://127.0.0.1:9333/devtools/browser/x", 9333) == \
        "ws://192.0.2.10:9333/devtools/browser/x"


@pytest.mark.parametrize("profile_id, port", [("wrong", 9333), ("prof-1", 19876)])
async def test_launch_refuses_ambiguous_profile_endpoints(profile_id, port):
    api = client(lambda _request: httpx.Response(200, json={
        "ok": True, "profileId": profile_id, "debugPort": port,
    }))
    with pytest.raises(AntClientError, match="profileId|dedicated profile debugPort"):
        await api.launch("prof-1")


async def test_launch_without_debug_port_fails():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "profileId": "prof-1"})

    api = client(handler)
    with pytest.raises(AntClientError, match="debugPort"):
        await api.launch("prof-1")


async def test_launch_refusal_surfaces_error():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "error": "profile is running"})

    api = client(handler)
    with pytest.raises(AntClientError, match="profile is running"):
        await api.launch("prof-1")


async def test_runtime_stop_sends_unique_match_mode():
    bodies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.read().decode())
        return httpx.Response(200, json={"ok": True})

    api = client(handler)
    await api.runtime_stop("prof-1")
    assert '"profileId":"prof-1"' in bodies[0]
    assert '"matchMode":"unique"' in bodies[0]


async def test_wait_devtools_returns_ws_url():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.port == 9333
        assert "X-Ant-Api-Key" not in request.headers
        return httpx.Response(200, json={
            "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/browser/abc",
        })

    api = client(handler)
    ws = await api.wait_devtools(9333, timeout=1)
    assert ws == "ws://127.0.0.1:9333/devtools/browser/abc"


async def test_wait_devtools_refuses_a_shared_browser_url():
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.port == 9333
        return httpx.Response(200, json={
            "webSocketDebuggerUrl": "ws://127.0.0.1:19876/devtools/browser/active",
        })

    with pytest.raises(AntClientError, match="invalid browser URL"):
        await client(handler).wait_devtools(9333, timeout=0)


async def test_two_profile_engines_connect_reconnect_and_release_independently(monkeypatch):
    profiles = {name: f"prof-{name}" for name in ("left", "right")}
    ports = {"prof-left": 9311, "prof-right": 9322}
    running: set[str] = set()
    browser_ids = {9311: "browser-left", 9322: "browser-right"}
    sockets = []

    class Socket:
        def __init__(self, url):
            self.url = url

        async def close(self):
            pass

    async def connect(url):
        socket = Socket(url)
        sockets.append(socket)
        return socket

    async def handler(request):
        path = request.url.path
        port = request.url.port
        if port in browser_ids:
            browser_id = browser_ids[port]
            if path == "/json/list":
                return httpx.Response(200, json=[{"id": f"target-{browser_id}"}])
            assert path == "/json/version"
            return httpx.Response(200, json={
                "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/{browser_id}",
            })
        assert port == 19876
        if path == "/api/profiles":
            return httpx.Response(200, json={"profiles": [
                {"profileName": f"muse2api-{name}", "profileId": profile_id}
                for name, profile_id in profiles.items()
            ]})
        if path.endswith("/status"):
            profile_id = path.split("/")[-2]
            return httpx.Response(200, json={
                "ok": True, "running": profile_id in running,
                "debugPort": ports[profile_id] if profile_id in running else 0,
            })
        if request.method == "PATCH":
            assert path.rsplit("/", 1)[-1] not in running
            return httpx.Response(200, json={"ok": True})
        if path == "/api/launch":
            profile_id = json.loads(request.content)["profileId"]
            running.add(profile_id)
            return httpx.Response(200, json={
                "ok": True, "profileId": profile_id, "debugPort": ports[profile_id],
                "cdpUrl": "http://127.0.0.1:19876",
            })
        assert path == "/api/runtime/stop"
        running.remove(json.loads(request.content)["profileId"])
        return httpx.Response(200, json={"ok": True})

    backend = AntBackend(Settings(_env_file=None))
    backend.client = client(handler)
    monkeypatch.setattr(CDPSession, "connect", connect)
    left, right = await asyncio.gather(
        backend.acquire(Account(id="left"), None),
        backend.acquire(Account(id="right"), None),
    )
    assert left.ws_url == "ws://127.0.0.1:9311/devtools/browser/browser-left"
    assert right.ws_url == "ws://127.0.0.1:9322/devtools/browser/browser-right"
    assert await backend.client.targets(left.port) == [{"id": "target-browser-left"}]
    assert await backend.client.targets(right.port) == [{"id": "target-browser-right"}]
    assert backend.client.page_ws_url(right.port, "target-browser-right") == (
        "ws://127.0.0.1:9322/devtools/page/target-browser-right"
    )
    assert (await backend.reconnect(left)).browser.url == left.ws_url
    browser_ids[9311] = "replacement"
    with pytest.raises(AntClientError, match="browser identity changed"):
        await backend.reconnect(left)
    assert len(sockets) == 3
    browser_ids[9311] = "browser-left"
    await backend.release(left)
    assert running == {"prof-right"}
    browser_ids[9322] = "external-replacement"
    await backend.release(right)
    assert running == {"prof-right"}


async def test_ant_backend_refuses_to_modify_an_existing_running_profile():
    def handler(request):
        if request.url.path == "/api/profiles":
            return httpx.Response(200, json=[
                {"profileId": "existing", "profileName": "muse2api-example"},
            ])
        assert request.method == "GET" and request.url.path == "/api/profiles/existing/status"
        return httpx.Response(200, json={"ok": True, "running": True, "debugPort": 9333})

    backend = AntBackend(Settings(_env_file=None))
    backend.client = client(handler)
    with pytest.raises(AntClientError, match="already running"):
        await backend.acquire(Account(id="example"), None)


async def test_cancelled_acquisition_stops_its_launch_and_never_connects(monkeypatch):
    launch_pending = asyncio.Event()
    finish_launch = asyncio.Event()
    backend = AntBackend(Settings(_env_file=None))

    async def launch(profile_id):
        launch_pending.set()
        await finish_launch.wait()
        return {"profileId": profile_id, "debugPort": 9333}

    monkeypatch.setattr(backend.client, "ensure_profile", AsyncMock(return_value={
        "profileId": "example",
    }))
    monkeypatch.setattr(backend.client, "require_stopped", AsyncMock())
    monkeypatch.setattr(backend.client, "verify_profile_port", AsyncMock())
    monkeypatch.setattr(backend.client, "runtime_stop", AsyncMock())
    monkeypatch.setattr(backend.client, "wait_devtools", AsyncMock())
    monkeypatch.setattr(backend.client, "launch", launch)

    acquire = asyncio.create_task(backend.acquire(Account(id="example"), None))
    await launch_pending.wait()
    acquire.cancel()
    finish_launch.set()
    with pytest.raises(asyncio.CancelledError):
        await acquire

    backend.client.runtime_stop.assert_awaited_once_with("example")
    backend.client.wait_devtools.assert_not_awaited()


async def test_wait_devtools_times_out():
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("not up yet")

    api = client(handler)
    with pytest.raises(AntClientError, match="did not answer"):
        await api.wait_devtools(9333, timeout=0.05)


async def test_list_profiles_accepts_wrapped_and_bare_lists():
    def wrapped(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"profiles": [{"profileId": "p1"}]})

    assert await client(wrapped).list_profiles() == [{"profileId": "p1"}]

    def bare(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"profileId": "p2"}])

    assert await client(bare).list_profiles() == [{"profileId": "p2"}]


def test_ensure_profile_downgrades_socks5h():
    bodies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        bodies.append(request.read().decode())
        return httpx.Response(201, json={"profileId": "prof-3"})

    api = client(handler)
    asyncio.run(api.ensure_profile(
        name="muse2api-acc_c", user_data_dir="/z",
        proxy_url="socks5h://u%40x:p%2Fss@1.2.3.4:1080",
    ))
    assert '"proxyMode":"local"' in bodies[0]
    # Ant 1.9.7 answers HTTP 500 for socks5h; the launcher still resolves names in-proxy.
    assert '"proxyConfig":"socks5://u%40x:p%2Fss@1.2.3.4:1080"' in bodies[0]


async def test_create_sends_only_supported_fields():
    """Ant 1.9.7 rejects unknown keys and empty arrays (verified on the server)."""
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"profileId": "p1", "profileName": "n"})

    api = client(handler)
    await api.create_profile({
        "profileName": "n", "userDataDir": "/d", "fingerprintArgs": [],
        "launchArgs": ["--no-sandbox"], "startUrls": [], "tags": [], "keywords": [],
        "groupId": "g",
    })
    body = seen[0]["profile"]
    assert set(body) == {"profileName", "userDataDir", "launchArgs"}
    assert body["launchArgs"] == ["--no-sandbox"]
