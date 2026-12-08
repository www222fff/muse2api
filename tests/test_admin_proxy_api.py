"""End-to-end tests for the admin proxy pool API (``api/routes/admin_proxies.py``).

Covers the operator surface built on ``ProxyPool``: CRUD, account bindings, the
health check pass and the paste importer. The importer tests drive the endpoints
through a stub parser (``admin_proxies._parser``) so they do not depend on the
shared ``imports/proxy_parser`` module landing first; one test additionally
exercises the real parser when it is installed.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from muse2api.api.routes import admin_proxies
from muse2api.config import Settings
from muse2api.imports.types import ImportIssue, ProxyDraft, ProxyParseResult

CLEAN_URL = "http://user:secret@10.0.0.5:8080"
CLEAN_DISPLAY = "http://10.0.0.5:8080"


# ---------------------------------------------------------------- helpers
def _services(client: TestClient) -> Any:
    return getattr(client.app, "state").services


def _create_proxy(client: TestClient, admin: dict[str, str], **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"url": CLEAN_URL, "name": "px-a", **overrides}
    response = client.post("/admin/proxies", headers=admin, json=body)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _create_account(client: TestClient, admin: dict[str, str], label: str) -> dict[str, Any]:
    response = client.post("/admin/accounts", headers=admin, json={
        "label": label,
        "cookies": {"hatch_sess": f"session-{label}", "hatch_native_auth_device": "fixture"},
    })
    assert response.status_code == 200, response.text
    return response.json()["account"]


def _assert_passwords_masked(payload: Any) -> None:
    """Every ``password`` in a response body is the mask or empty."""
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key == "password":
                assert value in {"***", ""}, payload
            else:
                _assert_passwords_masked(value)
    elif isinstance(payload, list):
        for item in payload:
            _assert_passwords_masked(item)


def _fake_parser() -> Any:
    """Stub for ``parse_proxy_document``: two usable drafts plus one broken line."""

    def parse(text: str, *, default_protocol: str = "http", name_prefix: str = "pool",
              max_items: int = 2000) -> ProxyParseResult:
        _ = (default_protocol, name_prefix, max_items)
        assert text  # the route validates this before calling out
        return ProxyParseResult(
            format="lines",
            items=[
                ProxyDraft(host="10.0.0.5", port=8080, protocol="http", username="user",
                           password="secret", name="", line=1),
                ProxyDraft(host="10.0.0.6", port=1080, protocol="socks5", password="topsecret",
                           name="socks-six", line=2),
            ],
            issues=[ImportIssue(line=3, raw="nonsense-line", reason="not a proxy URL")],
        )

    return parse


@pytest.fixture
def stub_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin_proxies, "_parser", lambda: _fake_parser())


# ---------------------------------------------------------------- auth
def test_proxy_endpoints_require_the_admin_key(client: TestClient, auth: dict[str, str]):
    assert client.get("/admin/proxies").status_code == 401
    assert client.get("/admin/proxies", headers=auth).status_code == 401
    assert client.post("/admin/proxies", json={"url": CLEAN_URL}).status_code == 401
    assert client.post("/admin/proxies/check", json={}).status_code == 401
    assert client.post("/admin/import/preview", json={"text": CLEAN_URL}).status_code == 401
    denied = client.get("/admin/proxies", headers=auth).json()
    assert denied["error"]["code"] == "invalid_api_key"


# ---------------------------------------------------------------- CRUD
def test_proxy_crud_roundtrip(client: TestClient, admin: dict[str, str]):
    created = _create_proxy(client, admin, tags=["fast"], priority=5, max_accounts=2)
    assert created["password"] == "***"
    assert created["has_auth"] is True
    assert created["url"] == CLEAN_DISPLAY  # credentials never leave the server
    assert created["protocol"] == "http" and created["port"] == 8080
    assert created["username"] == "user"
    assert created["tags"] == ["fast"] and created["priority"] == 5
    assert created["source"] == "manual"
    _assert_passwords_masked(created)

    listed = client.get("/admin/proxies", headers=admin).json()
    assert [row["id"] for row in listed["data"]] == [created["id"]]
    assert listed["data"][0]["account_ids"] == []
    assert listed["stats"] == {"total": 1, "healthy": 1, "unhealthy": 0,
                               "bound_accounts": 0, "free": 1}
    _assert_passwords_masked(listed)

    patched = client.patch(f"/admin/proxies/{created['id']}", headers=admin, json={
        "name": "renamed", "priority": 9, "enabled": False, "password": "***"})
    assert patched.status_code == 200, patched.text
    data = patched.json()["data"]
    assert (data["name"], data["priority"], data["enabled"]) == ("renamed", 9, False)
    pool = _services(client).proxies
    assert pool.get(created["id"]).password == "secret"  # "***" means "keep it"
    assert pool.get(created["id"]).url == CLEAN_URL

    replaced = client.patch(f"/admin/proxies/{created['id']}", headers=admin,
                            json={"url": "socks5://10.1.1.1:1080"}).json()["data"]
    assert replaced["protocol"] == "socks5" and replaced["host"] == "10.1.1.1"
    assert replaced["username"] == "" and replaced["has_auth"] is False
    assert pool.get(created["id"]).url == "socks5://10.1.1.1:1080"

    deleted = client.delete(f"/admin/proxies/{created['id']}", headers=admin)
    assert deleted.json() == {"ok": True, "unbound": []}
    assert client.get("/admin/proxies", headers=admin).json()["data"] == []
    assert client.delete(f"/admin/proxies/{created['id']}", headers=admin).status_code == 404


def test_proxy_create_accepts_bare_host_port(client: TestClient, admin: dict[str, str]):
    created = _create_proxy(client, admin, url="10.0.0.9:3128")
    assert created["url"] == "http://10.0.0.9:3128"
    assert created["name"] == "px-a"


def test_proxy_create_rejects_bad_url(client: TestClient, admin: dict[str, str]):
    for bad in ("not a proxy", "http://host-without-port", "ftp://1.2.3.4:21", ""):
        response = client.post("/admin/proxies", headers=admin, json={"url": bad})
        assert response.status_code == 400, (bad, response.text)
        assert response.json()["error"]["code"] == "invalid_request"
        assert "secret" not in response.text


def test_proxy_create_reuses_an_endpoint_only_once(client: TestClient, admin: dict[str, str]):
    _create_proxy(client, admin)
    duplicate = client.post("/admin/proxies", headers=admin, json={"url": CLEAN_URL})
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "proxy_conflict"
    assert len(client.get("/admin/proxies", headers=admin).json()["data"]) == 1


# ---------------------------------------------------------------- bindings
def test_bind_unbind_and_rebind(client: TestClient, admin: dict[str, str], settings: Settings):
    first_proxy = _create_proxy(client, admin)
    second_proxy = _create_proxy(client, admin, url="http://10.0.0.7:8080", name="px-b",
                                 max_accounts=3)
    account = _create_account(client, admin, "one")
    other = _create_account(client, admin, "two")
    path = f"/admin/accounts/{account['id']}/proxy"

    def persisted_proxy_id() -> Any:
        rows = json.loads(settings.accounts_file.read_text(encoding="utf-8"))
        return {row["id"]: row["proxy_id"] for row in rows}[account["id"]]

    bound = client.post(path, headers=admin, json={"proxy_id": first_proxy["id"]})
    assert bound.status_code == 200, bound.text
    assert bound.json()["data"]["proxy_id"] == first_proxy["id"]
    assert _services(client).proxies.bound_proxy_id(account["id"]) == first_proxy["id"]
    assert persisted_proxy_id() == first_proxy["id"]  # written to accounts.json, not just memory
    listed = {row["id"]: row for row in client.get("/admin/proxies", headers=admin).json()["data"]}
    assert listed[first_proxy["id"]]["account_ids"] == [account["id"]]
    assert listed[first_proxy["id"]]["id"] == first_proxy["id"]

    # The account projection is persisted, so a restart sees the binding too.
    accounts = {row["id"]: row for row in
                client.get("/admin/accounts", headers=admin).json()["data"]}
    assert accounts[account["id"]]["proxy_id"] == first_proxy["id"]

    # Rebinding moves the account; the old proxy is free again.
    moved = client.post(path, headers=admin, json={"proxy_id": second_proxy["id"]})
    assert moved.json()["data"]["proxy_id"] == second_proxy["id"]
    assert _services(client).proxies.accounts_on(first_proxy["id"]) == []

    unbound = client.post(path, headers=admin, json={"proxy_id": None})
    assert unbound.status_code == 200
    assert unbound.json()["data"]["proxy_id"] is None
    assert _services(client).proxies.bound_proxy_id(account["id"]) is None
    assert persisted_proxy_id() is None
    _assert_passwords_masked(unbound.json())

    # Unbinding an account that holds nothing is a no-op, not an error.
    again = client.post(f"/admin/accounts/{other['id']}/proxy", headers=admin,
                        json={"proxy_id": None})
    assert again.status_code == 200 and again.json()["data"]["proxy_id"] is None


def test_bind_unknown_account_or_proxy(client: TestClient, admin: dict[str, str]):
    proxy = _create_proxy(client, admin)
    account = _create_account(client, admin, "one")
    missing_account = client.post("/admin/accounts/acc_nope/proxy", headers=admin,
                                  json={"proxy_id": proxy["id"]})
    assert missing_account.status_code == 404
    missing_proxy = client.post(f"/admin/accounts/{account['id']}/proxy", headers=admin,
                                json={"proxy_id": "px_nope"})
    assert missing_proxy.status_code == 404
    assert missing_proxy.json()["error"]["code"] == "proxy_not_found"


def test_max_accounts_is_enforced(client: TestClient, admin: dict[str, str]):
    proxy = _create_proxy(client, admin, max_accounts=1)
    first = _create_account(client, admin, "one")
    second = _create_account(client, admin, "two")
    assert client.post(f"/admin/accounts/{first['id']}/proxy", headers=admin,
                       json={"proxy_id": proxy["id"]}).status_code == 200
    refused = client.post(f"/admin/accounts/{second['id']}/proxy", headers=admin,
                          json={"proxy_id": proxy["id"]})
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "proxy_conflict"

    # Raising the limit lets the second account in.
    assert client.patch(f"/admin/proxies/{proxy['id']}", headers=admin,
                        json={"max_accounts": 2}).status_code == 200
    assert client.post(f"/admin/accounts/{second['id']}/proxy", headers=admin,
                       json={"proxy_id": proxy["id"]}).status_code == 200


def test_max_accounts_cannot_drop_below_bindings(client: TestClient, admin: dict[str, str]):
    proxy = _create_proxy(client, admin, max_accounts=2)
    for label in ("one", "two"):
        account = _create_account(client, admin, label)
        client.post(f"/admin/accounts/{account['id']}/proxy", headers=admin,
                    json={"proxy_id": proxy["id"]})
    lowered = client.patch(f"/admin/proxies/{proxy['id']}", headers=admin,
                           json={"max_accounts": 1})
    assert lowered.status_code == 409
    assert lowered.json()["error"]["code"] == "proxy_conflict"
    assert _services(client).proxies.get(proxy["id"]).max_accounts == 2


def test_disabled_proxy_cannot_be_bound(client: TestClient, admin: dict[str, str]):
    proxy = _create_proxy(client, admin, enabled=False)
    account = _create_account(client, admin, "one")
    refused = client.post(f"/admin/accounts/{account['id']}/proxy", headers=admin,
                          json={"proxy_id": proxy["id"]})
    assert refused.status_code == 409


# ---------------------------------------------------------------- delete with bindings
def test_delete_bound_proxy_needs_force_and_clears_the_account(client: TestClient, admin: dict[str, str]):
    proxy = _create_proxy(client, admin)
    account = _create_account(client, admin, "one")
    client.post(f"/admin/accounts/{account['id']}/proxy", headers=admin,
                json={"proxy_id": proxy["id"]})

    refused = client.delete(f"/admin/proxies/{proxy['id']}", headers=admin)
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "proxy_conflict"
    assert len(client.get("/admin/proxies", headers=admin).json()["data"]) == 1

    forced = client.delete(f"/admin/proxies/{proxy['id']}?force=true", headers=admin)
    assert forced.status_code == 200, forced.text
    assert forced.json() == {"ok": True, "unbound": [account["id"]]}

    listed = client.get("/admin/accounts", headers=admin).json()["data"]
    assert listed[0]["proxy_id"] is None
    assert client.get("/admin/proxies", headers=admin).json()["stats"]["total"] == 0
    assert _services(client).proxies.bound_proxy_id(account["id"]) is None


# ---------------------------------------------------------------- health check
def test_proxy_check(client: TestClient, admin: dict[str, str], monkeypatch: pytest.MonkeyPatch):
    proxy = _create_proxy(client, admin)
    pool = _services(client).proxies

    async def fake_check_one(entry: Any, *, probe_ip: bool = False) -> Any:
        assert probe_ip is False
        entry.is_healthy = True
        entry.latency_ms = 12.5
        return entry

    monkeypatch.setattr(pool, "check_one", fake_check_one)
    checked = client.post("/admin/proxies/check", headers=admin, json={})
    assert checked.status_code == 200
    body = checked.json()
    assert (body["ok"], body["checked"], body["healthy"]) == (True, 1, 1)
    assert body["stats"]["healthy"] == 1
    assert pool.get(proxy["id"]).latency_ms == 12.5

    tagged = client.post("/admin/proxies/check", headers=admin,
                         json={"ids": [proxy["id"]], "probe_ip": False})
    assert tagged.json()["checked"] == 1

    missing = client.post("/admin/proxies/check", headers=admin, json={"ids": ["px_nope"]})
    assert missing.status_code == 404


# ---------------------------------------------------------------- preview
def test_preview_masks_passwords(client: TestClient, admin: dict[str, str], stub_parser: None):
    response = client.post("/admin/import/preview", headers=admin,
                           json={"kind": "proxy", "text": "10.0.0.5:8080\n10.0.0.6:1080"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kind"] == "proxy" and body["format"] == "lines"
    first, second = body["items"]
    assert first["url"] == CLEAN_DISPLAY and first["has_auth"] is True
    assert first["username"] == "user" and first["line"] == 1
    assert second["url"] == "socks5://10.0.0.6:1080" and second["has_auth"] is True
    assert second["name"] == "socks-six"
    assert "password" not in first
    assert body["issues"] == [{"line": 3, "raw": "nonsense-line", "reason": "not a proxy URL"}]
    assert "secret" not in response.text


def test_preview_dispatches_on_kind(client: TestClient, admin: dict[str, str]):
    # An account paste is parsed by the account importer, never the proxy one.
    response = client.post("/admin/import/preview", headers=admin,
                           json={"kind": "account", "text": "a@b.co----pw"})
    assert response.status_code == 200
    body = response.json()
    assert body["kind"] == "account"
    assert body["items"][0]["email"] == "a@b.co"


def test_preview_rejects_oversize_text(client: TestClient, admin: dict[str, str], stub_parser: None):
    response = client.post("/admin/import/preview", headers=admin,
                           json={"text": "x" * (admin_proxies.MAX_IMPORT_BYTES + 1)})
    assert response.status_code == 400
    assert "1 MiB" in response.json()["error"]["message"]


def test_preview_without_a_parser_answers_501(client: TestClient, admin: dict[str, str],
                                              monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(admin_proxies, "_parser", lambda: None)
    response = client.post("/admin/import/preview", headers=admin, json={"text": CLEAN_URL})
    assert response.status_code == 501


# ---------------------------------------------------------------- commit
def test_commit_persists_and_skips_duplicates(client: TestClient, admin: dict[str, str], stub_parser: None):
    body = {"kind": "proxy", "text": "10.0.0.5:8080\n10.0.0.6:1080"}
    first = client.post("/admin/import/commit", headers=admin, json=body)
    assert first.status_code == 200, first.text
    assert first.json() == {"kind": "proxy", "format": "lines", "created": 2, "skipped": 0,
                            "updated": 0, "bound": 0, "errors": []}
    assert "secret" not in first.text

    listed = client.get("/admin/proxies", headers=admin).json()
    assert listed["stats"]["total"] == 2
    assert {row["url"] for row in listed["data"]} == {CLEAN_DISPLAY, "socks5://10.0.0.6:1080"}
    assert all(row["source"] == "import" for row in listed["data"])
    _assert_passwords_masked(listed)
    assert _services(client).proxies.get(listed["data"][0]["id"]).password in {"secret", "topsecret"}

    again = client.post("/admin/import/commit", headers=admin, json=body).json()
    assert (again["created"], again["skipped"]) == (0, 2)
    assert client.get("/admin/proxies", headers=admin).json()["stats"]["total"] == 2


def test_commit_on_conflict_update(client: TestClient, admin: dict[str, str], stub_parser: None):
    existing = _create_proxy(client, admin, priority=100)
    assert existing["url"] == CLEAN_DISPLAY
    body = {"text": "10.0.0.5:8080", "on_conflict": "update", "priority": 7}
    result = client.post("/admin/import/commit", headers=admin, json=body).json()
    # Draft 0 matches the existing endpoint; draft 1 (socks5) is new.
    assert (result["created"], result["updated"], result["skipped"]) == (1, 1, 0)
    updated = _services(client).proxies.get(existing["id"])
    assert updated.priority == 7
    assert client.get("/admin/proxies", headers=admin).json()["stats"]["total"] == 2


def test_commit_honours_include(client: TestClient, admin: dict[str, str], stub_parser: None):
    result = client.post("/admin/import/commit", headers=admin,
                         json={"text": "two lines", "include": [1]}).json()
    assert (result["created"], result["skipped"]) == (1, 1)
    urls = [row["url"] for row in client.get("/admin/proxies", headers=admin).json()["data"]]
    assert urls == ["socks5://10.0.0.6:1080"]


def test_proxies_import_shortcut(client: TestClient, admin: dict[str, str], stub_parser: None):
    response = client.post("/admin/proxies/import", headers=admin, json={"text": "lines"})
    assert response.status_code == 200, response.text
    assert response.json()["created"] == 2


def test_commit_auto_bind_pairs_accounts_and_proxies(client: TestClient, admin: dict[str, str],
                                                     stub_parser: None):
    first = _create_account(client, admin, "one")
    second = _create_account(client, admin, "two")
    pool = _services(client).pool
    pool.get(first["id"]).created_at = 100.0  # deterministic creation order
    pool.get(second["id"]).created_at = 200.0

    result = client.post("/admin/import/commit", headers=admin,
                         json={"text": "two lines", "auto_bind": True}).json()
    assert (result["created"], result["bound"]) == (2, 2)
    proxies = _services(client).proxies.all()
    assert len(proxies) == 2
    assert pool.get(first["id"]).proxy_id == proxies[0].id
    assert pool.get(second["id"]).proxy_id == proxies[1].id
    assert _services(client).proxies.stats()["bound_accounts"] == 2

    listed = {row["id"]: row for row in client.get("/admin/accounts", headers=admin).json()["data"]}
    assert listed[first["id"]]["proxy_id"] == proxies[0].id
    assert listed[second["id"]]["proxy_id"] == proxies[1].id


def test_commit_auto_bind_needs_matching_counts(client: TestClient, admin: dict[str, str],
                                                stub_parser: None):
    _create_account(client, admin, "one")
    result = client.post("/admin/import/commit", headers=admin,
                         json={"text": "two lines", "auto_bind": True}).json()
    assert (result["created"], result["bound"]) == (2, 0)
    assert _services(client).proxies.stats()["bound_accounts"] == 0


# ---------------------------------------------------------------- real parser
def test_preview_with_the_real_parser(client: TestClient, admin: dict[str, str]):
    """Runs once ``imports/proxy_parser`` exists; keeps the wiring honest."""
    module = pytest.importorskip("muse2api.imports.proxy_parser")
    assert callable(getattr(module, "parse_proxy_document", None))
    assert admin_proxies._parser() is not None
    response = client.post("/admin/import/preview", headers=admin,
                           json={"text": "http://user:secret@10.9.9.9:8080"})
    assert response.status_code == 200, response.text
    assert "secret" not in response.text
    for item in response.json()["items"]:
        assert "password" not in item
