"""Full-resolution image upgrade: the chat bubble shows a ~500px preview of the
generated image; the original (e.g. 3840x2160) only exists inside the viewer
that opens on click. ``_upgrade_to_fullres`` must fetch that original, fall back
to the preview when the viewer never shows a bigger image, and always close the
viewer again."""

from __future__ import annotations

import asyncio
import base64
import itertools

import pytest

from muse2api.accounts import Account
from muse2api.config import Settings
from muse2api.drivers.browser import dom
from muse2api.drivers.browser.driver import BrowserDriver, _Tab


class _FakeSession:
    closed = False

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def driver(tmp_path, monkeypatch) -> BrowserDriver:
    drv = BrowserDriver(Settings(_env_file=None, data_dir=tmp_path, account_max_concurrency=2))  # type: ignore[call-arg]
    ids = itertools.count()

    async def fake_open(account: Account) -> _Tab:
        return _Tab(account.id, "ctx", f"t{next(ids)}", _FakeSession())  # type: ignore[arg-type]

    monkeypatch.setattr(drv, "_open_tab", fake_open)
    return drv


@pytest.fixture
def fast(monkeypatch):
    import muse2api.drivers.browser.driver as mod

    real_sleep = asyncio.sleep
    monkeypatch.setattr(mod.asyncio, "sleep", lambda s: real_sleep(0))
    monkeypatch.setattr(BrowserDriver, "_FULLRES_POLL", 0)

PREVIEW = {"tid": "hatch-chat-attachment-presentation-image", "kind": "image",
           "src": "blob:preview", "w": 498, "h": 280}
FULL_B64 = base64.b64encode(b"\x89PNG-full").decode()


class _ViewerSession:
    """Scripts the three viewer steps: open -> (poll) big image present -> close.

    ``bigger`` False means the viewer only ever shows the same preview."""

    def __init__(self, bigger: bool, *, fail_fetch: bool = False) -> None:
        self.bigger = bigger
        self.fail_fetch = fail_fetch
        self.calls: list[str] = []

    async def evaluate(self, expr, **_):
        self.calls.append(expr)
        if expr == dom.OPEN_FULLRES_PREVIEW:
            return "clicked"
        if expr == dom.VIEWER_FULLRES_IMG:
            return {"src": "blob:full", "w": 3840, "h": 2160} if self.bigger else None
        if expr.startswith("(async () => {") and "fetch(" in expr and "blob:full" in expr:
            if self.fail_fetch:
                return {"ok": False, "err": "boom"}
            return {"ok": True, "mime": "image/png", "b64": FULL_B64}
        if expr == dom.CLOSE_FULLRES_VIEWER:
            return "closed"
        return {}


async def test_fullres_upgrade_fetches_the_viewer_original(driver, fast):
    tab = _Tab("a0", "ctx", "t", _ViewerSession(bigger=True))  # type: ignore[arg-type]
    out = await driver._upgrade_to_fullres(tab, dict(PREVIEW))
    assert out is not None
    assert out["src"] == "blob:full" and out["w"] == 3840 and out["h"] == 2160
    s = tab.session
    # order: open -> look -> close (fetch happens later in _download)
    assert s.calls[0] == dom.OPEN_FULLRES_PREVIEW
    assert dom.VIEWER_FULLRES_IMG in s.calls
    assert s.calls[-1] == dom.CLOSE_FULLRES_VIEWER


async def test_fullres_upgrade_falls_back_when_viewer_shows_nothing_bigger(driver, fast):
    tab = _Tab("a0", "ctx", "t", _ViewerSession(bigger=False))  # type: ignore[arg-type]
    out = await driver._upgrade_to_fullres(tab, dict(PREVIEW))
    assert out is None
    assert tab.session.calls[-1] == dom.CLOSE_FULLRES_VIEWER  # viewer closed anyway


async def test_download_prefers_fullres_and_returns_its_bytes(driver, fast, monkeypatch):
    tab = _Tab("a0", "ctx", "t", _ViewerSession(bigger=True))  # type: ignore[arg-type]
    r = await driver._download(tab, dict(PREVIEW), "image")
    assert r.data == b"\x89PNG-full"
    assert (r.width, r.height) == (3840, 2160) and r.mime == "image/png"


async def test_download_falls_back_to_preview_when_fullres_fails(driver, fast):
    s = _ViewerSession(bigger=True, fail_fetch=True)
    # preview fetch still works
    async def evaluate(expr, **_):
        if expr.startswith("(async () => {") and "fetch(" in expr and "blob:preview" in expr:
            return {"ok": True, "mime": "image/webp", "b64": base64.b64encode(b"WEBP").decode()}
        return await _ViewerSession.evaluate(s, expr)
    s.evaluate = evaluate  # type: ignore[method-assign]
    tab = _Tab("a0", "ctx", "t", s)  # type: ignore[arg-type]
    r = await driver._download(tab, dict(PREVIEW), "image")
    assert r.data == b"WEBP" and (r.width, r.height) == (498, 280)


async def test_video_download_without_a_testid_card_skips_the_viewer(driver, fast):
    """A video attachment that is already a real <video> element (no poster card)
    is downloaded as-is; the viewer is not needed."""
    s = _ViewerSession(bigger=True)
    async def evaluate(expr, **_):
        if expr.startswith("(async () => {") and "fetch(" in expr:
            return {"ok": True, "mime": "video/mp4", "b64": base64.b64encode(b"MP4").decode()}
        if expr == dom.OPEN_VIDEO_VIEWER:
            return "missing"
        return await _ViewerSession.evaluate(s, expr)
    s.evaluate = evaluate  # type: ignore[method-assign]
    tab = _Tab("a0", "ctx", "t", s)  # type: ignore[arg-type]
    r = await driver._download(tab, {"src": "blob:v", "kind": "video", "w": 1280, "h": 720}, "video")
    assert r.data == b"MP4"
    assert dom.OPEN_FULLRES_PREVIEW not in s.calls


async def test_fullres_upgrade_disabled_by_setting(driver, fast, monkeypatch):
    monkeypatch.setattr(driver.settings, "image_fullres", False)
    tab = _Tab("a0", "ctx", "t", _ViewerSession(bigger=True))  # type: ignore[arg-type]
    assert await driver._upgrade_to_fullres(tab, dict(PREVIEW)) is None
    assert tab.session.calls == []
