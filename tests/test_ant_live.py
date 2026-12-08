"""Opt-in smoke test for a disposable local Ant Browser instance."""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from muse2api.accounts.model import Account
from muse2api.accounts.proxies import JsonProxyStore, ProxyEntry, ProxyPool
from muse2api.config import Settings
from muse2api.drivers.browser.backends.ant import AntBackend
from muse2api.drivers.browser.egress import verify_browser_exit
from muse2api.errors import ProxyUnavailable

_ECHO = "http://egress.muse2api.invalid/ip"


@asynccontextmanager
async def _echo_proxy(address: str):
    """Return a test address only for the synthetic origin and never forward traffic."""
    requests = []

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            target = request.split(b"\r\n", 1)[0].split()
            if len(target) == 3 and target[:2] == [b"GET", _ECHO.encode()]:
                requests.append(target[1])
                status, body = "200 OK", address.encode()
            else:
                status, body = "403 Forbidden", b""
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: text/plain\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body,
            )
            await writer.drain()
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            writer.close()

    async with await asyncio.start_server(respond, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        yield ProxyEntry(host="127.0.0.1", port=port), requests


@pytest.mark.skipif(not os.getenv("MUSE2API_TEST_ANT_URL"), reason="requires disposable Ant instance")
async def test_live_ant_profiles_keep_distinct_cdp_and_proxy_routes(tmp_path):
    url = os.environ["MUSE2API_TEST_ANT_URL"]
    parsed = urlsplit(url)
    assert parsed.scheme == "http" and parsed.hostname == "127.0.0.1"
    settings = Settings(
        _env_file=None, data_dir=tmp_path, driver="browser", browser_backend="ant",
        ant_api_url=url, ant_api_key=os.getenv("MUSE2API_TEST_ANT_KEY", ""),
        ant_core_id=os.getenv("MUSE2API_TEST_ANT_CORE", ""),
        browser_launch_args="--disable-background-networking --disable-component-update",
    )
    backend = AntBackend(settings)
    await backend.client.wait_ready(timeout=30)
    pool = ProxyPool(JsonProxyStore(settings.proxies_file), health_url=_ECHO,
                     ip_echo_url=_ECHO, strict=True)
    accounts = [Account(id=f"smoke-{uuid4().hex}") for _ in range(2)]
    async with (
        _echo_proxy("192.0.2.1") as (first, first_requests),
        _echo_proxy("192.0.2.2") as (second, second_requests),
    ):
        try:
            for entry in (first, second):
                await pool.add(entry)
            await pool.check()
            for account, entry in zip(accounts, (first, second), strict=True):
                await pool.bind(account.id, entry.id)

            results = await asyncio.gather(
                backend.acquire(accounts[0], first), backend.acquire(accounts[1], second),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            left, right = results
            assert left.profile_id != right.profile_id
            assert left.port != right.port
            await asyncio.gather(
                verify_browser_exit(left, _ECHO, first.exit_ip),
                verify_browser_exit(right, _ECHO, second.exit_ip),
            )
            assert len(first_requests) >= 3 and len(second_requests) >= 3
            with pytest.raises(ProxyUnavailable, match="does not match"):
                await verify_browser_exit(left, _ECHO, second.exit_ip)

            await left.browser.close()
            assert await backend.reconnect(left) is left
            await backend.release(left)
            assert not (await backend.client.profile_status(left.profile_id))["running"]
            await verify_browser_exit(right, _ECHO, second.exit_ip)
        finally:
            await backend.shutdown()
            profiles = await backend.client.list_profiles()
            names = {f"muse2api-{account.id}" for account in accounts}
            for profile in profiles:
                if profile.get("profileName") in names:
                    await backend.client.delete_profile(profile["profileId"])
