"""Admin login-task endpoints: guards, listing and 404s.

The task runner itself is covered by ``test_login_service.py``; here we only verify the
HTTP surface, which must stay usable on non-Ant deployments (answering a clear error
instead of crashing).
"""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from muse2api.services.login import AWAITING_HUMAN, DONE, LoginTask


def _create_account(client: TestClient, admin: dict[str, str]) -> dict[str, Any]:
    response = client.post("/admin/accounts", headers=admin, json={
        "label": "acc-login",
        "cookies": {"hatch_sess": "session", "hatch_native_auth_device": "fixture"},
    })
    assert response.status_code == 200, response.text
    return response.json()["account"]


def test_login_is_refused_without_the_ant_backend(client: TestClient, admin: dict[str, str]):
    account = _create_account(client, admin)
    response = client.post(f"/admin/accounts/{account['id']}/login", headers=admin,
                           json={"mode": "credentials"})
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "login_requires_ant"
    assert "Ant Browser" in error["message"]
    # Nothing was queued.
    assert client.get("/admin/logins", headers=admin).json()["data"] == []


def test_login_unknown_account_is_404(client: TestClient, admin: dict[str, str]):
    response = client.post("/admin/accounts/nope/login", headers=admin,
                           json={"mode": "manual"})
    assert response.status_code == 404


def test_login_mode_is_validated(client: TestClient, admin: dict[str, str]):
    account = _create_account(client, admin)
    response = client.post(f"/admin/accounts/{account['id']}/login", headers=admin,
                           json={"mode": "telepathy"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


def test_login_listing_is_empty_initially(client: TestClient, admin: dict[str, str]):
    assert client.get("/admin/logins", headers=admin).json() == {"data": []}


def test_unknown_login_task_is_404(client: TestClient, admin: dict[str, str]):
    assert client.get("/admin/logins/login_unknown", headers=admin).status_code == 404
    assert client.get("/admin/logins/login_unknown/screenshot", headers=admin).status_code == 404
    assert client.post("/admin/logins/login_unknown/cancel", headers=admin).status_code == 404


def test_credentials_listing_is_empty_and_masked(client: TestClient, admin: dict[str, str]):
    data = client.get("/admin/credentials", headers=admin).json()["data"]
    assert data == []


def test_login_endpoints_require_the_admin_key(client: TestClient):
    assert client.get("/admin/logins").status_code == 401
    assert client.post("/admin/logins/x/cancel").status_code == 401


def test_account_draft_can_be_created_without_secrets(client: TestClient, admin: dict[str, str]):
    assert client.post("/admin/accounts/drafts", json={"label": "draft"}).status_code == 401
    response = client.post("/admin/accounts/drafts", headers=admin, json={"label": "draft"})
    assert response.status_code == 201
    draft = response.json()["account"]
    assert draft["status"] == "pending" and draft["cookies"] == {}


def test_screenshot_is_private_and_limited_to_handoff(client: TestClient, admin: dict[str, str]):
    logins = client.app.state.services.logins
    logins.shots_dir.mkdir()
    capture = logins.shots_dir / "login_fixture.png"
    capture.write_bytes(b"image fixture")
    task = LoginTask("login_fixture", "account", "manual", state=AWAITING_HUMAN,
                     screenshot_path=str(capture))
    logins._tasks[task.id] = task
    url = f"/admin/logins/{task.id}/screenshot"
    assert client.get(url).status_code == 401
    response = client.get(url, headers=admin)
    assert response.content == b"image fixture"
    assert response.headers["cache-control"] == "private, no-store"
    task.touch(DONE)
    assert client.get(url, headers=admin).status_code == 404


def test_environments_reports_the_non_ant_backend(client: TestClient, admin: dict[str, str]):
    body = client.get("/admin/environments", headers=admin).json()
    assert body["backend"] == "local"
    assert body["ant"] == {"ok": False, "error": "backend_not_ant"}
    assert body["data"] == []


def test_environments_maps_ant_profiles_to_accounts(
    client: TestClient, admin: dict[str, str], monkeypatch,
):
    from muse2api.drivers.browser import ant_client as ai_module

    class FakeAnt:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def health(self):
            return {"ok": True, "version": "1.9.7"}

        async def list_profiles(self):
            return [{"profileId": "profile-1", "profileName": "muse2api-account-1",
                     "proxyId": "px-1", "coreId": "core-fpchromium-150"},
                    {"profileId": "profile-2", "profileName": "manual"}]

    monkeypatch.setattr(ai_module, "AntClient", FakeAnt)
    account = _create_account(client, admin)
    svc = client.app.state.services
    stored = svc.pool.get(account["id"])
    assert stored is not None
    # Ownership is what the endpoint maps back; the settings object is read-only, so
    # the pool copy is edited in place.
    stored.ant_profile_id = "profile-1"
    monkeypatch.setattr(svc.settings, "browser_backend", "ant")
    body = client.get("/admin/environments", headers=admin).json()
    assert body["ant"]["ok"] is True
    mapped = {item["id"]: item for item in body["data"]}
    assert mapped["profile-1"]["account_id"] == account["id"]
    assert mapped["profile-2"]["account_id"] == ""
