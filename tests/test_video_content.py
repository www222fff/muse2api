"""``GET /v1/videos/{id}/content``: the download half of the OpenAI ``client.videos`` round-trip.

Hermes Agent's ``video_gen`` tool and the OpenAI SDK poll ``GET /videos/{id}`` until ``status``
is terminal and then fetch ``GET /videos/{id}/content``. The poll route already exists and its
``succeeded`` status is already accepted by both clients; these tests pin the missing piece.
"""

from __future__ import annotations

import time

from fastapi.testclient import TestClient


def _wait_terminal(client: TestClient, auth: dict[str, str], task_id: str) -> dict:
    task: dict = {}
    for _ in range(200):
        task = client.get(f"/v1/videos/{task_id}", headers=auth).json()
        if task["status"] not in ("queued", "running"):
            break
        time.sleep(0.02)
    return task


def test_video_content_streams_mp4(client: TestClient, auth: dict[str, str]):
    task_id = client.post(
        "/v1/videos", headers=auth, json={"prompt": "waves", "duration": 5}
    ).json()["id"]
    task = _wait_terminal(client, auth, task_id)
    assert task["status"] == "succeeded", task

    r = client.get(f"/v1/videos/{task_id}/content", headers=auth)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("video/mp4")
    assert len(r.content) > 0
    # Same bytes the poll route's ``result.url`` hands out.
    media_name = task["result"]["url"].rsplit("/", 1)[-1]
    assert r.content == client.get(f"/v1/media/{media_name}").content


def test_video_content_requires_auth(client: TestClient, auth: dict[str, str]):
    task_id = client.post("/v1/videos", headers=auth, json={"prompt": "waves"}).json()["id"]
    _wait_terminal(client, auth, task_id)
    assert client.get(f"/v1/videos/{task_id}/content").status_code == 401


def test_video_content_before_finish_is_not_500(client: TestClient, auth: dict[str, str]):
    """Asking before the job is done must be a clean 409 (or 200 if the mock already finished)."""
    task_id = client.post("/v1/videos", headers=auth, json={"prompt": "waves"}).json()["id"]
    r = client.get(f"/v1/videos/{task_id}/content", headers=auth)
    assert r.status_code in (200, 409), r.text


def test_video_content_409_while_running_names_the_task(settings, auth: dict[str, str]):
    """With a slow driver the 409 branch is actually hit; its message must carry the real task id.

    Guards against an unbraced ``{id}`` in an f-string leaking ``<built-in function id>`` —
    caught on a real account, invisible to the instant mock above.
    """
    from fastapi.testclient import TestClient as _TC

    from muse2api.app import create_app
    from muse2api.drivers.mock import MockDriver

    app = create_app(settings, MockDriver(delay=0.5))
    with _TC(app) as slow:
        task_id = slow.post("/v1/videos", headers=auth, json={"prompt": "waves"}).json()["id"]
        r = slow.get(f"/v1/videos/{task_id}/content", headers=auth)
        assert r.status_code == 409, r.text
        assert task_id in r.text
        assert "built-in" not in r.text


def test_video_content_after_failure_is_409(client: TestClient, auth: dict[str, str], monkeypatch):
    """A failed job has nothing to download; report the job's own error instead of a bare 404."""
    gateway = client.app.state.services.gateway

    async def boom(req, **kw):  # noqa: ANN001, ANN003
        raise RuntimeError("upstream refused")

    monkeypatch.setattr(gateway, "generate_video", boom)
    task_id = client.post("/v1/videos", headers=auth, json={"prompt": "waves"}).json()["id"]
    task = _wait_terminal(client, auth, task_id)
    assert task["status"] == "failed", task

    r = client.get(f"/v1/videos/{task_id}/content", headers=auth)
    assert r.status_code == 409, r.text
    assert "upstream refused" in r.text


def test_video_content_not_found(client: TestClient, auth: dict[str, str]):
    r = client.get("/v1/videos/task_does_not_exist/content", headers=auth)
    assert r.status_code == 404
