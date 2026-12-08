"""Tests for account credentials, TOTP generation, replay protection and storage."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import time

import pyotp
import pytest

from muse2api.accounts.credentials import (
    Credentials,
    JsonCredentialStore,
    ReplayError,
    ReplayGuard,
    codes_for,
    current_step,
    generate_for_login,
    mask_secret,
    totp_code,
)

pytestmark = pytest.mark.filterwarnings("ignore::pyotp.exceptions.InsecureSecretWarning")

SECRET = "JBSWY3DPEHPK3PXP"
# Any second that is comfortably inside a 30s step and far from the epoch.
NOW = 1_700_000_000.0


# --------------------------------------------------------------------------- TOTP codes


def test_totp_code_matches_pyotp_known_vector() -> None:
    reference = pyotp.TOTP(SECRET).at(0)
    assert totp_code(SECRET, at=0) == reference
    assert reference == "282760"
    assert len(totp_code(SECRET, at=0)) == 6


def test_totp_code_accepts_grouped_and_lowercase_secrets() -> None:
    expected = totp_code(SECRET, at=0)
    assert totp_code("JBSW Y3DP EHPK 3PXP", at=0) == expected
    assert totp_code("JBSW-Y3DP-EHPK-3PXP", at=0) == expected
    assert totp_code(SECRET.lower(), at=0) == expected


def test_totp_code_honours_digits_period_and_algorithm() -> None:
    expected = pyotp.TOTP(SECRET, digits=8, interval=60, digest=hashlib.sha256).at(NOW)
    code = totp_code(SECRET, at=NOW, digits=8, period=60, algorithm="SHA256")
    assert code == expected
    assert len(code) == 8
    assert code != totp_code(SECRET, at=NOW, digits=8, period=60, algorithm="SHA1")

    sha512 = pyotp.TOTP(SECRET, digest=hashlib.sha512).at(NOW)
    assert totp_code(SECRET, at=NOW, algorithm="sha512") == sha512

    # period=60: the same code covers [0, 60) and changes at 60.
    assert totp_code(SECRET, at=0, period=60) == totp_code(SECRET, at=59, period=60)
    assert totp_code(SECRET, at=0, period=60) != totp_code(SECRET, at=60, period=60)


@pytest.mark.parametrize("bad_secret", ["", "0189", "not base32!", "MZXW6"])
def test_totp_code_rejects_invalid_secret(bad_secret: str) -> None:
    with pytest.raises(ValueError) as info:
        totp_code(bad_secret, at=0)
    if bad_secret:
        assert bad_secret not in str(info.value)


def test_totp_code_rejects_bad_parameters() -> None:
    with pytest.raises(ValueError):
        totp_code(SECRET, at=0, digits=0)
    with pytest.raises(ValueError):
        totp_code(SECRET, at=0, period=0)
    with pytest.raises(ValueError):
        totp_code(SECRET, at=0, algorithm="MD5")
    with pytest.raises(ValueError):
        totp_code(SECRET, at=0, window=-1)


def test_clock_drift_window_still_yields_a_code() -> None:
    at = 29.0  # one second before the step boundary
    assert totp_code(SECRET, at=at) == pyotp.TOTP(SECRET).at(at)
    drifted = totp_code(SECRET, at=at, window=1)
    assert drifted == pyotp.TOTP(SECRET).at(at)
    assert len(drifted) == 6
    # The window skips pre-epoch candidates instead of raising.
    assert len(totp_code(SECRET, at=5, window=3)) == 6


def test_current_step() -> None:
    assert current_step(30, at=0) == 0
    assert current_step(30, at=29.999) == 0
    assert current_step(30, at=30) == 1
    assert current_step(60, at=59) == 0
    assert current_step(60, at=60) == 1
    with pytest.raises(ValueError):
        current_step(0, at=0)


def test_codes_for_returns_neighbouring_steps() -> None:
    base = current_step(30, at=NOW)
    entries = codes_for(SECRET, at=NOW, span=1)
    assert [step for step, _ in entries] == [base - 1, base, base + 1]
    for step, code in entries:
        assert code == totp_code(SECRET, at=step * 30)
    assert [step for step, _ in codes_for(SECRET, at=NOW, span=0)] == [base]
    with pytest.raises(ValueError):
        codes_for(SECRET, at=NOW, span=-1)


# --------------------------------------------------------------------------- masking


def test_mask_secret_boundaries() -> None:
    assert mask_secret("") == ""
    assert mask_secret("abc") == "***"
    assert mask_secret("abcdef") == "******"
    assert mask_secret("abcdefg") == "ab***fg"
    assert mask_secret(SECRET) == "JB" + "*" * 12 + "XP"
    assert len(mask_secret(SECRET)) == len(SECRET)


def test_credentials_repr_and_str_are_masked() -> None:
    creds = Credentials(
        account_id="acct-1",
        email="user@example.com",
        password="hunter2-pass",
        totp_secret=SECRET,
    )
    for text in (repr(creds), str(creds)):
        assert "hunter2-pass" not in text
        assert SECRET not in text
        assert "***" in text
        assert mask_secret(SECRET) in text


def test_credentials_dict_roundtrip() -> None:
    creds = Credentials(
        account_id="acct-1",
        email="user@example.com",
        password="hunter2-pass",
        totp_secret=SECRET,
        totp_issuer="muse",
        totp_digits=8,
        totp_period=60,
        totp_algorithm="SHA256",
        label="main",
        source="manual",
        last_used_step=42,
    )
    assert Credentials.from_dict(creds.to_dict()) == creds
    assert Credentials.from_dict({"account_id": "x"}).totp_digits == 6
    with pytest.raises(ValueError):
        Credentials.from_dict({"email": "user@example.com"})
    with pytest.raises(ValueError):
        Credentials.from_dict("not-a-mapping")  # type: ignore[arg-type]


# --------------------------------------------------------------------------- replay


def test_replay_guard_blocks_and_releases() -> None:
    guard = ReplayGuard()
    guard.reserve(SECRET, 100)
    with pytest.raises(ReplayError):
        guard.reserve(SECRET, 100)
    guard.reserve(SECRET, 101)
    guard.release(SECRET, 100)
    guard.reserve(SECRET, 100)
    guard.clear(SECRET)
    guard.reserve(SECRET, 100)


def test_replay_guard_normalizes_secret_formatting() -> None:
    guard = ReplayGuard()
    guard.reserve("JBSW Y3DP EHPK 3PXP", 7)
    with pytest.raises(ReplayError):
        guard.reserve(SECRET, 7)
    guard.release(SECRET.lower(), 7)
    guard.reserve(SECRET, 7)


def test_replay_guard_evicts_oldest_entry() -> None:
    guard = ReplayGuard(max_entries=2)
    guard.reserve(SECRET, 1)
    guard.reserve(SECRET, 2)
    guard.reserve(SECRET, 3)  # evicts step 1
    guard.reserve(SECRET, 1)  # allowed again
    with pytest.raises(ReplayError):
        guard.reserve(SECRET, 3)
    with pytest.raises(ValueError):
        ReplayGuard(max_entries=0)


def test_replay_error_is_runtime_error() -> None:
    assert issubclass(ReplayError, RuntimeError)


def test_generate_for_login_returns_code_and_step() -> None:
    creds = Credentials(account_id="acct-1", totp_secret=SECRET)
    code, step = generate_for_login(creds, at=NOW)
    assert step == current_step(30, at=NOW)
    assert code == totp_code(SECRET, at=NOW)
    assert code == pyotp.TOTP(SECRET).at(NOW)
    assert creds.last_used_step == step


def test_generate_for_login_rejects_consumed_step() -> None:
    step = current_step(30, at=NOW)
    creds = Credentials(account_id="acct-1", totp_secret=SECRET, last_used_step=step)
    with pytest.raises(ReplayError):
        generate_for_login(creds, at=NOW)

    creds.last_used_step = step - 1
    code, used = generate_for_login(creds, at=NOW)
    assert used == step
    assert code
    with pytest.raises(ReplayError):
        generate_for_login(creds, at=NOW)


def test_generate_for_login_uses_replay_guard() -> None:
    guard = ReplayGuard()
    at = NOW + 30
    first = Credentials(account_id="acct-1", totp_secret=SECRET)
    code, step = generate_for_login(first, at=at, window=1, replay_guard=guard)
    assert code and step == current_step(30, at=at)

    second = Credentials(account_id="acct-2", totp_secret=SECRET)
    with pytest.raises(ReplayError):
        generate_for_login(second, at=at, replay_guard=guard)
    assert second.last_used_step == 0

    guard.release(SECRET, step)
    second.last_used_step = step - 1
    retried, retried_step = generate_for_login(second, at=at, replay_guard=guard)
    assert retried_step == step
    assert retried == pyotp.TOTP(SECRET).at(at)


def test_generate_for_login_releases_reservation_on_bad_secret() -> None:
    creds = Credentials(account_id="acct-1", totp_secret="0189")
    guard = ReplayGuard()
    step = current_step(30, at=NOW)
    with pytest.raises(ValueError):
        generate_for_login(creds, at=NOW, replay_guard=guard)
    assert creds.last_used_step == 0
    guard.reserve("0189", step)  # reservation was released, so this must not raise


# --------------------------------------------------------------------------- store


def _creds(account_id: str = "acct-1", **overrides: object) -> Credentials:
    values: dict[str, object] = {
        "account_id": account_id,
        "email": "user@example.com",
        "password": "hunter2-pass",
        "totp_secret": SECRET,
        "label": "main",
        "source": "manual",
    }
    values.update(overrides)
    return Credentials(**values)  # type: ignore[arg-type]


async def test_store_upsert_get_all_delete(tmp_path) -> None:
    path = tmp_path / "credentials.json"
    store = JsonCredentialStore(path)
    await store.load()
    assert await store.all() == []

    first = _creds("acct-1")
    second = _creds("acct-2", email="other@example.com")
    await store.upsert(first)
    await store.upsert(second)
    assert await store.get("acct-1") == first
    assert [item.account_id for item in await store.all()] == ["acct-1", "acct-2"]

    assert await store.delete("acct-1") is True
    assert await store.get("acct-1") is None
    assert await store.delete("acct-1") is False
    assert [item.account_id for item in await store.all()] == ["acct-2"]
    assert path.is_file()
    assert list(tmp_path.glob(".credentials.*")) == []


async def test_store_upsert_replaces_same_account(tmp_path) -> None:
    store = JsonCredentialStore(tmp_path / "credentials.json")
    await store.upsert(_creds("acct-1", label="old"))
    await store.upsert(_creds("acct-1", label="new"))
    items = await store.all()
    assert len(items) == 1
    assert items[0].label == "new"


async def test_store_persists_across_instances(tmp_path) -> None:
    path = tmp_path / "credentials.json"
    store = JsonCredentialStore(path)
    await store.upsert(_creds("acct-1", last_used_step=9))

    fresh = JsonCredentialStore(path)
    assert await fresh.get("acct-1") is None  # load() is explicit
    await fresh.load()
    loaded = await fresh.get("acct-1")
    assert loaded == _creds("acct-1", last_used_step=9)
    assert loaded is not None
    assert loaded.password == "hunter2-pass"
    assert loaded.totp_secret == SECRET


async def test_store_load_missing_and_empty_files(tmp_path) -> None:
    missing = JsonCredentialStore(tmp_path / "nope" / "credentials.json")
    await missing.load()
    assert await missing.all() == []

    empty_path = tmp_path / "empty.json"
    empty_path.write_text("", encoding="utf-8")
    empty = JsonCredentialStore(empty_path)
    await empty.load()
    assert await empty.all() == []


async def test_store_get_by_email_is_case_insensitive(tmp_path) -> None:
    store = JsonCredentialStore(tmp_path / "credentials.json")
    creds = _creds("acct-1", email="User@Example.COM")
    await store.upsert(creds)
    assert await store.get_by_email("user@example.com") == creds
    assert await store.get_by_email("  USER@EXAMPLE.COM ") == creds
    assert await store.get_by_email("nobody@example.com") is None
    assert await store.get_by_email("") is None


async def test_store_bad_json_raises_value_error_without_echo(tmp_path) -> None:
    path = tmp_path / "credentials.json"
    path.write_text('{"password": "hunter2-leak",', encoding="utf-8")
    store = JsonCredentialStore(path)
    with pytest.raises(ValueError) as info:
        await store.load()
    message = str(info.value)
    assert str(path) in message
    assert "hunter2-leak" not in message
    assert "password" not in message
    assert "{" not in message


async def test_store_bad_structure_raises_value_error_without_echo(tmp_path) -> None:
    path = tmp_path / "credentials.json"
    path.write_text(json.dumps([{"email": "user@example.com"}]), encoding="utf-8")
    store = JsonCredentialStore(path)
    with pytest.raises(ValueError) as info:
        await store.load()
    message = str(info.value)
    assert str(path) in message
    assert "user@example.com" not in message


async def test_store_tolerates_unknown_json_fields(tmp_path) -> None:
    path = tmp_path / "credentials.json"
    path.write_text(
        json.dumps([{"account_id": "acct-1", "future_field": 1, "totp_digits": "8"}]),
        encoding="utf-8",
    )
    store = JsonCredentialStore(path)
    await store.load()
    loaded = await store.get("acct-1")
    assert loaded is not None
    assert loaded.totp_digits == 8
    assert loaded.totp_algorithm == "SHA1"


async def test_store_writes_mode_0600(tmp_path, monkeypatch) -> None:
    path = tmp_path / "credentials.json"
    store = JsonCredentialStore(path)
    calls: list[int] = []
    real_chmod = os.chmod

    def spy(target, mode, *, follow_symlinks=True):
        calls.append(mode)
        return real_chmod(target, mode, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "chmod", spy)
    await store.upsert(_creds("acct-1"))

    assert calls == [0o600]
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    else:  # Windows cannot express 0600 through st_mode; chmod must still succeed.
        assert path.is_file()


async def test_store_public_view_masks_secrets(tmp_path) -> None:
    store = JsonCredentialStore(tmp_path / "credentials.json")
    await store.upsert(_creds("acct-1"))
    await store.upsert(
        Credentials(account_id="acct-2", email="empty@example.com")
    )
    view = store.public_view()
    assert [entry["account_id"] for entry in view] == ["acct-1", "acct-2"]

    entry = view[0]
    assert entry["password"] == "***"
    assert entry["totp_secret"] == mask_secret(SECRET)
    assert entry["has_password"] is True
    assert entry["has_totp"] is True

    blank = view[1]
    assert blank["password"] == ""
    assert blank["totp_secret"] == ""
    assert blank["has_password"] is False
    assert blank["has_totp"] is False

    blob = json.dumps(view)
    assert "hunter2-pass" not in blob
    assert SECRET not in blob


def test_public_view_on_empty_store_is_empty(tmp_path) -> None:
    assert JsonCredentialStore(tmp_path / "credentials.json").public_view() == []


async def test_store_load_is_idempotent(tmp_path) -> None:
    path = tmp_path / "credentials.json"
    store = JsonCredentialStore(path)
    await store.upsert(_creds("acct-1"))
    await store.load()
    await store.load()
    assert [item.account_id for item in await store.all()] == ["acct-1"]
    assert current_step(30, at=time.time()) >= 0
