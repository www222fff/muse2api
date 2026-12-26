"""Generated video lands in the chat bubble as a poster-only card: its
``data-testid`` ends in ``-presentation-video`` and its aria-label names the
``.mp4``, but the card holds only a ~498px ``<img>``. The real ``<video>``
(1280x720, readyState 4) is mounted only inside the lightbox that opens on
click. The attachment must therefore be classified as ``video`` from the
testid, and the download must open the viewer to grab the real file."""

from __future__ import annotations

import base64
import json
import shutil
import subprocess

import pytest
from tests.test_browser_tabs import DONE, _media_tab, driver, fast  # noqa: F401

from muse2api.drivers.browser import dom
from muse2api.drivers.browser.driver import BrowserDriver, _Tab

VIDEO_CARD = {"tid": "hatch-chat-attachment-presentation-video", "kind": "video",
              "src": "blob:poster", "w": 498, "h": 280}
MP4_B64 = base64.b64encode(b"\x00\x00\x00\x18ftypMP4").decode()


def _video_session(*, video_in_viewer: bool = True, fail_fetch: bool = False):
    """Scripts open -> (poll) video present -> close, then the blob fetch."""
    from tests.test_browser_tabs import _ScriptedSession
    s = _ScriptedSession([])
    calls: list[str] = []

    async def evaluate(expr, **_):
        calls.append(expr)
        if expr == dom.OPEN_VIDEO_VIEWER:
            return "clicked"
        if expr == dom.VIEWER_VIDEO:
            return {"src": "blob:mp4", "w": 1280, "h": 720} if video_in_viewer else None
        if expr == dom.CLOSE_FULLRES_VIEWER:
            return "closed"
        if expr.startswith("(async () => {") and "fetch(" in expr:
            if fail_fetch and "blob:mp4" in expr:
                return {"ok": False, "err": "boom"}
            if "blob:mp4" in expr:
                return {"ok": True, "mime": "video/mp4", "b64": MP4_B64}
            return {"ok": True, "mime": "image/webp", "b64": base64.b64encode(b"WEBP").decode()}
        return {}

    s.evaluate = evaluate  # type: ignore[method-assign]
    s.calls = calls  # type: ignore[attr-defined]
    return s


def test_state_sorts_a_video_card_by_testid():
    """The CHAT_STATE snippet must label a poster-only card as ``video``.

    Runs the real JS against a fake DOM shaped like muse.ai's card."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    js = """
      const mk = (tid, src, w, h) => ({
        getAttribute: (k) => k === 'data-testid' ? tid : null,
        querySelector: (s) => s === 'video' ? null : {currentSrc: src, src, naturalWidth: w, naturalHeight: h, videoWidth: 0, videoHeight: 0},
      });
      globalThis.document = {
        querySelectorAll: (sel) => sel.includes('hatch-chat-attachment')
          ? [mk('hatch-chat-attachment-presentation-video', 'blob:poster', 498, 280),
             mk('hatch-chat-attachment-presentation-image', 'blob:img', 498, 498)]
          : [],
        querySelector: () => null, body: {innerText: ''},
      };
      """
    proc = subprocess.run([node, "-e", js + "\nconsole.log(JSON.stringify((" + dom.CHAT_STATE + ").attachments));"],
                          capture_output=True, text=True, timeout=20, check=False)
    assert proc.returncode == 0, proc.stderr
    atts = json.loads(proc.stdout.strip().splitlines()[-1])
    assert [a["kind"] for a in atts] == ["video", "image"]
    assert atts[0]["src"] == "blob:poster" and (atts[0]["w"], atts[0]["h"]) == (498, 280)


async def test_wait_media_accepts_a_poster_only_video_card(driver, fast, monkeypatch):  # noqa: F811
    """``_wait_media`` must return as soon as the poster card is on the page,
    instead of waiting (until timeout) for a <video> that never shows up."""
    async def send(tab, text):
        tab.session.states[:] = [{**DONE, "agentCount": 1, "attachments": [VIDEO_CARD]}]
    monkeypatch.setattr(driver, "_send", send)
    tab = _media_tab([{**DONE, "agentCount": 0}, {**DONE, "agentCount": 1, "attachments": [VIDEO_CARD]}])
    att = await driver._wait_media(tab, {"agentCount": 0, "attachments": []}, "video", 30,
                                   on_progress=None, cancel=None)
    assert att == VIDEO_CARD


async def test_video_download_opens_viewer_and_returns_mp4(driver, fast, monkeypatch):  # noqa: F811
    monkeypatch.setattr(BrowserDriver, "_FULLRES_POLL", 0)
    s = _video_session()
    tab = _Tab("a0", "ctx", "t", s)  # type: ignore[arg-type]
    r = await driver._download(tab, dict(VIDEO_CARD), "video")
    assert r.data.startswith(b"\x00\x00\x00\x18ftypMP4")
    assert (r.width, r.height, r.mime) == (1280, 720, "video/mp4")
    # order inside the upgrade: open -> read -> close; the mp4 fetch happens after
    assert s.calls[0] == dom.OPEN_VIDEO_VIEWER
    assert s.calls.index(dom.CLOSE_FULLRES_VIEWER) < next(i for i, c in enumerate(s.calls) if "fetch(" in c)


async def test_video_download_falls_back_to_poster_when_viewer_has_no_video(driver, fast, monkeypatch):  # noqa: F811
    monkeypatch.setattr(BrowserDriver, "_FULLRES_POLL", 0)
    s = _video_session(video_in_viewer=False)
    tab = _Tab("a0", "ctx", "t", s)  # type: ignore[arg-type]
    r = await driver._download(tab, dict(VIDEO_CARD), "video")
    # fell back to the card's own (image) blob: wrong bytes, but not a crash,
    # and the caller gets the poster dims so it can see what happened.
    assert r.data == b"WEBP" and (r.width, r.height) == (498, 280)
    assert dom.CLOSE_FULLRES_VIEWER in s.calls  # viewer closed before the fallback fetch


async def test_video_download_falls_back_when_mp4_fetch_fails(driver, fast, monkeypatch):  # noqa: F811
    monkeypatch.setattr(BrowserDriver, "_FULLRES_POLL", 0)
    s = _video_session(fail_fetch=True)
    tab = _Tab("a0", "ctx", "t", s)  # type: ignore[arg-type]
    r = await driver._download(tab, dict(VIDEO_CARD), "video")
    assert r.data == b"WEBP"
