"""Paste-an-account-list parser: separators, 2FA classification and redaction."""

from __future__ import annotations

from muse2api.imports.account_parser import (
    FORMAT_COLON,
    FORMAT_DASHES,
    FORMAT_JSON,
    FORMAT_MIXED,
    FORMAT_TAB,
    parse_account_document,
)

SECRET = "JBSWY3DPEHPK3PXP"


def test_email_dash_password():
    result = parse_account_document("user1@example.com----pass1")
    (draft,) = result.items
    assert (draft.email, draft.password) == ("user1@example.com", "pass1")
    assert not draft.has_totp
    assert result.format == FORMAT_DASHES


def test_third_field_secret_is_classified_as_a_secret():
    result = parse_account_document(f"a@b.co----pw----{SECRET}")
    assert result.items[0].totp_secret == SECRET
    assert result.items[0].totp_is_code is False


def test_third_field_six_digit_code_is_a_one_off():
    result = parse_account_document("a@b.co----pw----123456")
    draft = result.items[0]
    assert draft.totp_is_code is True
    assert draft.totp_secret == "123456"


def test_grouped_code_and_otpauth_url():
    grouped = parse_account_document("a@b.co----pw----123 456").items[0]
    assert grouped.totp_is_code is True
    assert grouped.totp_secret == "123456"
    url = parse_account_document(
        f"a@b.co----pw----otpauth://totp/Muse:a@b.co?secret={SECRET}&issuer=Acme").items[0]
    assert url.totp_secret == SECRET
    assert url.totp_issuer == "Acme"


def test_tab_pipe_and_space_separators():
    tab = parse_account_document("a@b.co\tpw\t" + SECRET)
    assert tab.format == FORMAT_TAB
    assert tab.items[0].totp_secret == SECRET
    pipe = parse_account_document("a@b.co|pw|" + SECRET)
    assert pipe.items[0].totp_secret == SECRET
    spaces = parse_account_document("a@b.co    pw")
    assert (spaces.items[0].email, spaces.items[0].password) == ("a@b.co", "pw")


def test_colon_separator_splits_once():
    result = parse_account_document("a@b.co:pw:with:colons")
    assert result.format == FORMAT_COLON
    assert result.items[0].password == "pw:with:colons"


def test_header_lines_are_skipped():
    result = parse_account_document("邮箱----密码----2FA\na@b.co----pw")
    assert len(result.items) == 1
    assert result.issues == []


def test_bad_lines_are_redacted():
    result = parse_account_document(
        "not-an-email----pw\nno-password@b.co----\na@b.co----pw----!!!badsecret")
    assert result.items == []
    joined = " ".join(issue.raw for issue in result.issues)
    assert "pw" not in joined
    assert all(issue.reason for issue in result.issues)


def test_duplicate_email_reported_once():
    result = parse_account_document("a@b.co----pw\nA@B.co----pw2")
    assert len(result.items) == 1
    assert "duplicate" in result.issues[0].reason


def test_mixed_separators_label():
    result = parse_account_document("a@b.co----pw\nc@d.co\tpw")
    assert result.format == FORMAT_MIXED


def test_json_objects_and_strings():
    result = parse_account_document(
        f'[{{"email": "a@b.co", "password": "pw", "totp": "{SECRET}"}},'
        ' "c@d.co----pw2"]')
    assert result.format == FORMAT_JSON
    assert [d.email for d in result.items] == ["a@b.co", "c@d.co"]
    assert result.items[0].totp_secret == SECRET


def test_json_bad_entries_reported():
    result = parse_account_document('[{"email": "x"}, 42]')
    assert result.items == []
    assert len(result.issues) == 2


def test_line_limit():
    text = "\n".join(f"u{i}@b.co----pw" for i in range(5))
    result = parse_account_document(text, max_items=3)
    assert len(result.items) == 3
    assert "3-line limit" in result.issues[-1].reason


def test_empty_document():
    assert parse_account_document("  \n\n").items == []
