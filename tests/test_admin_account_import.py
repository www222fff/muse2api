"""Account paste import: preview, commit and the secret-hygiene rules.

The concrete paste formats live in ``muse2api.imports.account_parser`` (covered by its own
tests). Here the parser is stubbed so this file pins the *route* contract: what preview may
reveal, what commit persists, and what happens to a one-off 6-digit code.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from muse2api.api.routes import admin_proxies
from muse2api.imports.types import AccountDraft, AccountParseResult, ImportIssue


def _stub(*drafts: AccountDraft, format: str = "stub", issues: list[ImportIssue] | None = None):
    result = AccountParseResult(format=format, items=list(drafts), issues=issues or [])
    return lambda *args, **kwargs: result


@pytest.fixture
def stub_parser(monkeypatch: pytest.MonkeyPatch):
    def install(parser: Any) -> None:
        monkeypatch.setattr(admin_proxies, "_account_parser", lambda: parser)

    return install


def _preview(client: TestClient, admin: dict[str, str], text: str = "a@b.c----secret") -> Any:
    response = client.post("/admin/import/preview", headers=admin,
                           json={"kind": "account", "text": text})
    return response


def test_preview_hides_password_and_secret(
    client: TestClient, admin: dict[str, str], stub_parser
):
    stub_parser(_stub(
        AccountDraft(email="a@b.c", password="hunter2", totp_secret="JBSWY3DPEHPK3PXP",
                     label="甲方", line=1),
        AccountDraft(email="d@e.f", password="pw", line=2),
        format="email----password[----2fa]",
    ))
    response = _preview(client, admin)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kind"] == "account"
    assert body["format"] == "email----password[----2fa]"
    first, second = body["items"]
    assert first == {
        "index": 0, "email": "a@b.c", "label": "甲方",
        "has_password": True, "has_totp": True, "totp_is_code": False,
        "totp_issuer": "", "has_cookies": False, "line": 1,
    }
    assert second["has_totp"] is False
    # No secret material anywhere in the response.
    assert "hunter2" not in response.text
    assert "JBSWY3DPEHPK3PXP" not in response.text


def test_preview_reports_issues(client: TestClient, admin: dict[str, str], stub_parser):
    stub_parser(_stub(issues=[ImportIssue(line=3, raw="garbage", reason="no email")]))
    body = _preview(client, admin).json()
    assert body["items"] == []
    assert body["issues"] == [{"line": 3, "raw": "garbage", "reason": "no email"}]


def test_commit_creates_account_and_credentials(
    client: TestClient, admin: dict[str, str], stub_parser
):
    stub_parser(_stub(
        AccountDraft(email="new@user.io", password="pw-1", totp_secret="JBSWY3DPEHPK3PXP",
                     totp_issuer="Muse", label="新号", line=1),
        AccountDraft(email="old@user.io", password="pw-2", line=2),
    ))
    response = client.post("/admin/import/commit", headers=admin,
                           json={"kind": "account", "text": "x"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kind"] == "account"
    assert (body["created"], body["updated"], body["skipped"], body["credentials"]) == (2, 0, 0, 2)
    assert "JBSWY3DPEHPK3PXP" not in response.text

    accounts = client.get("/admin/accounts", headers=admin).json()["data"]
    by_email = {acc["meta"]["email"]: acc for acc in accounts}
    assert set(by_email) == {"new@user.io", "old@user.io"}
    assert by_email["new@user.io"]["label"] == "新号"
    assert by_email["new@user.io"]["status"] == "pending"
    assert by_email["new@user.io"]["login_state"] == "idle"

    creds = client.get("/admin/credentials", headers=admin).json()["data"]
    assert len(creds) == 2
    assert all(item["password"] == "***" for item in creds)
    assert {item["email"] for item in creds} == {"new@user.io", "old@user.io"}


def test_commit_never_stores_a_one_off_code(
    client: TestClient, admin: dict[str, str], stub_parser
):
    stub_parser(_stub(AccountDraft(email="code@user.io", password="pw",
                                   totp_secret="123456", totp_is_code=True, line=1)))
    assert client.post("/admin/import/commit", headers=admin,
                       json={"kind": "account", "text": "x"}).status_code == 200
    creds = client.get("/admin/credentials", headers=admin).json()["data"]
    assert len(creds) == 1
    assert creds[0]["totp_secret"] == ""


def test_commit_respects_on_conflict_skip(
    client: TestClient, admin: dict[str, str], stub_parser
):
    stub_parser(_stub(AccountDraft(email="dup@user.io", password="pw-1", line=1)))
    client.post("/admin/import/commit", headers=admin, json={"kind": "account", "text": "x"})

    stub_parser(_stub(AccountDraft(email="dup@user.io", password="pw-2", line=1)))
    body = client.post("/admin/import/commit", headers=admin,
                       json={"kind": "account", "text": "x", "on_conflict": "skip"}).json()
    assert (body["created"], body["skipped"], body["updated"]) == (0, 1, 0)
    assert len(client.get("/admin/accounts", headers=admin).json()["data"]) == 1

    body = client.post("/admin/import/commit", headers=admin,
                       json={"kind": "account", "text": "x", "on_conflict": "update"}).json()
    assert (body["created"], body["skipped"], body["updated"]) == (0, 0, 1)


def test_commit_include_subset(client: TestClient, admin: dict[str, str], stub_parser):
    stub_parser(_stub(
        AccountDraft(email="keep@user.io", line=1),
        AccountDraft(email="drop@user.io", line=2),
    ))
    body = client.post("/admin/import/commit", headers=admin,
                       json={"kind": "account", "text": "x", "include": [0]}).json()
    assert (body["created"], body["skipped"]) == (1, 1)
    emails = {a["meta"]["email"] for a in client.get("/admin/accounts", headers=admin).json()["data"]}
    assert emails == {"keep@user.io"}


def test_missing_parser_is_not_implemented(
    client: TestClient, admin: dict[str, str], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(admin_proxies, "_account_parser", lambda: None)
    response = _preview(client, admin)
    assert response.status_code == 501
    assert response.json()["error"]["code"] == "not_implemented"


def test_empty_text_is_rejected(client: TestClient, admin: dict[str, str], stub_parser):
    stub_parser(_stub())
    response = _preview(client, admin, text="   \n  ")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


def test_preview_with_the_real_parser(client: TestClient, admin: dict[str, str]):
    # No stub here: the shipped parser must accept the operator's paste format.
    text = "user1@example.com----pass1----JBSWY3DPEHPK3PXP\nuser2@example.com----pass2----123456"
    body = client.post("/admin/import/preview", headers=admin,
                       json={"kind": "account", "text": text}).json()
    assert body["format"] == "email----password[----2fa]"
    assert [(i["email"], i["has_password"], i["has_totp"], i["totp_is_code"])
            for i in body["items"]] == [
        ("user1@example.com", True, True, False),
        ("user2@example.com", True, True, True),
    ]
    assert "pass1" not in str(body) and "JBSWY3DPEHPK3PXP" not in str(body)

    committed = client.post("/admin/import/commit", headers=admin,
                            json={"kind": "account", "text": text}).json()
    assert (committed["created"], committed["credentials"]) == (2, 2)
    creds = {c["email"]: c for c in client.get("/admin/credentials", headers=admin).json()["data"]}
    # Secrets stay write-only: the listing masks them instead of echoing them back.
    assert creds["user1@example.com"]["totp_secret"].startswith("JB")
    assert set(creds["user1@example.com"]["totp_secret"]) <= set("JB*SPKX3DWHYZ")
    assert creds["user2@example.com"]["totp_secret"] == ""
