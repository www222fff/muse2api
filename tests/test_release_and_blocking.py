"""Tabs are released with their account; tracker hosts are blocked in Chromium."""

from __future__ import annotations

import asyncio
import itertools
from pathlib import Path

import pytest

from muse2api.accounts import Account
from muse2api.config import Settings
from muse2api.drivers.browser.chromium import (
    ChromiumProcess,
    blocked_url_patterns,
    host_resolver_rules,
)
from muse2api.drivers.browser.driver import BrowserDriver, _Tab


class _FakeSession:
    closed = False

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def driver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BrowserDriver:
    drv = BrowserDriver(Settings(_env_file=None, data_dir=tmp_path, account_max_concurrency=3))  # type: ignore[call-arg]
    ids = itertools.count()

    async def fakeOpen(account: Account) -> _Tab:
        return _Tab(account.id, "ctx", f"t{next(ids)}", _FakeSession())  # type: ignore[arg-type]

    monkeypatch.setattr(drv, "_open_tab", fakeOpen)
    return drv


ACC = Account(id="a0", cookies={"hatch_sess": "x"})
OTHER = Account(id="a1", cookies={"hatch_sess": "y"})


async def test_release_closes_idle_tabs_and_keeps_other_accounts(driver: BrowserDriver) -> None:
    a1, a2 = await driver._checkout(ACC), await driver._checkout(ACC)
    b1 = await driver._checkout(OTHER)
    for t in (a1, a2, b1):
        await driver._checkin(t)
    await driver.release_account(ACC.id)
    assert a1.closed and a2.closed and a1.session.closed
    assert not b1.closed
    assert (await driver.health())["tabs"] == 1


async def test_release_closes_a_busy_tab_at_checkin(driver: BrowserDriver) -> None:
    busy = await driver._checkout(ACC)
    await driver.release_account(ACC.id)
    assert not busy.closed and busy.stale  # the running request keeps its tab
    await driver._checkin(busy)
    assert busy.closed
    assert (await driver.health())["tabs"] == 0


async def test_release_cancels_warming(driver: BrowserDriver) -> None:
    started = asyncio.Event()

    async def slowWarm(account: Account) -> None:
        started.set()
        await asyncio.sleep(3600)

    driver._warming[ACC.id] = task = asyncio.create_task(slowWarm(ACC))
    await started.wait()
    await driver.release_account(ACC.id)
    assert task.cancelled() and ACC.id not in driver._warming


async def test_release_of_unknown_account_is_a_noop(driver: BrowserDriver) -> None:
    await driver.release_account("nope")
    assert (await driver.health())["tabs"] == 0


def test_block_hosts_are_cleaned_and_deduplicated(tmp_path: Path) -> None:
    s = Settings(_env_file=None, data_dir=tmp_path,  # type: ignore[call-arg]
                 browser_block_hosts=" Foo.com, *.bar.net ,,foo.com, .baz.org. ")
    assert s.block_hosts == ("foo.com", "bar.net", "baz.org")
    assert Settings(_env_file=None, data_dir=tmp_path, browser_block_hosts="").block_hosts == ()  # type: ignore[call-arg]


def test_default_blocks_the_pixel_iframes(tmp_path: Path) -> None:
    hosts = Settings(_env_file=None, data_dir=tmp_path).block_hosts  # type: ignore[call-arg]
    assert "fbthirdpartypixel.com" in hosts and "stripe.network" in hosts
    assert not any("muse.ai" in h for h in hosts)


def test_rules_and_patterns_cover_subdomains() -> None:
    assert host_resolver_rules(("a.com",)) == "MAP a.com ~NOTFOUND, MAP *.a.com ~NOTFOUND"
    assert blocked_url_patterns(("a.com",)) == ["*://a.com/*", "*://*.a.com/*"]


def test_chrome_args_carry_blocking_and_isolation(tmp_path: Path) -> None:
    proc = ChromiumProcess("chromium", 9222, tmp_path / "p",
                           block_hosts=("a.com",), site_isolation=False)
    args = proc._chrome_args()
    assert "--host-resolver-rules=MAP a.com ~NOTFOUND, MAP *.a.com ~NOTFOUND" in args
    assert "--disable-features=IsolateOrigins,site-per-process" in args
    assert args[-1] == "about:blank"
    plain = ChromiumProcess("chromium", 9222, tmp_path / "p")._chrome_args()
    assert not any(a.startswith(("--host-resolver-rules", "--disable-features")) for a in plain)


class _RecordingDriver:
    """Wraps the mock driver's release_account to record which accounts were released."""

    def __init__(self) -> None:
        self.released: list[str] = []

    async def __call__(self, account_id: str) -> None:
        self.released.append(account_id)


def test_admin_releases_tabs_on_delete_disable_and_new_cookies(settings: Settings) -> None:
    from fastapi.testclient import TestClient

    from muse2api.app import create_app
    from muse2api.drivers.mock import MockDriver

    drv = MockDriver(delay=0)
    rec = _RecordingDriver()
    drv.release_account = rec  # type: ignore[method-assign]
    admin = {"Authorization": "Bearer admin-key"}
    with TestClient(create_app(settings, drv)) as client:
        acc = client.post("/admin/accounts", headers=admin,
                          json={"cookies": {"hatch_sess": "one"}}).json()["account"]
        url = f"/admin/accounts/{acc['id']}"
        client.patch(url, headers=admin, json={"label": "renamed"})
        assert rec.released == []  # a label change keeps the tabs
        client.patch(url, headers=admin, json={"cookies": {"hatch_sess": "two"}})
        client.patch(url, headers=admin, json={"enabled": False})
        client.patch(url, headers=admin, json={"enabled": False})  # already off
        assert client.delete(url, headers=admin).status_code == 200
    assert rec.released == [acc["id"]] * 3
