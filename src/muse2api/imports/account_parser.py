"""Parse a pasted account list (email / password / optional 2FA).

The format operators actually paste is ``email----password`` with an optional third
field holding either a shared TOTP secret or a one-off 6-digit code::

    user1@example.com----pass1
    user2@example.com----pass2----JBSWY3DPEHPK3PXP
    user3@example.com----pass3----123456
    user4@example.com----pass4----otpauth://totp/Muse:user4?secret=JBSW...

Other separators are accepted because exports vary: tab, ``|``, ``;``, two or more
spaces, and (only when nothing else fits) the first ``:``. A JSON array of objects with
``email``/``password``/``totp`` keys works too.

A live 6-digit code is flagged ``totp_is_code`` so the caller can use it once and never
persist it; anything that is neither a code nor a plausible base32 secret is reported as
an issue on that line instead of being stored as a broken secret.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .types import (
    AccountDraft,
    AccountParseResult,
    ImportIssue,
    looks_like_otp_code,
    normalize_totp_secret,
    parse_otpauth,
    redact_line,
)

FORMAT_DASHES = "email----password[----2fa]"
FORMAT_TAB = "email<TAB>password[<TAB>2fa]"
FORMAT_PIPE = "email|password[|2fa]"
FORMAT_COLON = "email:password[:2fa]"
FORMAT_SPACES = "email password [2fa]"
FORMAT_JSON = "json"
FORMAT_MIXED = "mixed"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_HEADER_WORDS = frozenset({
    "账号", "帐号", "邮箱", "密码", "邮箱账号", "email", "username", "account", "user",
    "password", "2fa", "otp", "totp", "secret", "二次验证", "验证码", "备注",
})
_SEPARATORS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\s*-{3,}\s*"), FORMAT_DASHES),
    (re.compile(r"\t+"), FORMAT_TAB),
    (re.compile(r"\s*\|\s*"), FORMAT_PIPE),
    (re.compile(r"\s{2,}"), FORMAT_SPACES),
)


def parse_account_document(
    text: str,
    *,
    max_items: int = 500,
) -> AccountParseResult:
    """Parse ``text`` into account drafts, one per usable line, in input order."""
    stripped = (text or "").strip()
    if not stripped:
        return AccountParseResult(format=FORMAT_DASHES)
    if stripped[0] in "[{":
        return _parse_json(stripped, max_items=max_items)
    return _parse_lines(stripped.splitlines(), max_items=max_items)


def _parse_lines(lines: list[str], *, max_items: int) -> AccountParseResult:
    items: list[AccountDraft] = []
    issues: list[ImportIssue] = []
    formats: set[str] = set()
    seen: set[str] = set()
    overflow = False
    for lineno, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith(("#", "//")):
            continue
        if _is_header(line):
            continue
        if len(items) >= max_items:
            overflow = True
            break
        try:
            draft, fmt = _parse_line(line)
        except ValueError as exc:
            issues.append(ImportIssue(line=lineno, raw=_redact_account_line(raw), reason=str(exc)))
            continue
        draft.line = lineno
        key = draft.email.lower()
        if key in seen:
            issues.append(ImportIssue(
                line=lineno, raw=_redact_account_line(raw), reason="duplicate account"))
            continue
        seen.add(key)
        formats.add(fmt)
        items.append(draft)
    if overflow:
        issues.append(ImportIssue(
            line=0, raw="",
            reason=f"stopped at the {max_items}-line limit; import the rest separately"))
    return AccountParseResult(
        format=FORMAT_MIXED if len(formats) > 1 else (next(iter(formats)) if formats else FORMAT_DASHES),
        items=items,
        issues=issues,
    )


def _redact_account_line(line: str) -> str:
    """Keep only the first field (the account) and hide the rest of the line."""
    try:
        parts, _ = _split_fields(line.strip())
    except ValueError:
        parts = [line.strip()]
    first = parts[0].strip()
    if _EMAIL_RE.match(first):
        return f"{first}----***"
    return redact_line(first)[:60] + ("…" if len(first) > 60 else "")


def _is_header(line: str) -> bool:
    """A column header row (``邮箱----密码----2FA``), not an account."""
    if "@" in line:
        return False
    return any(word in line.lower() for word in _HEADER_WORDS) or bool(
        re.fullmatch(r"[\s\-|;\t]+", line))


def _split_fields(line: str) -> tuple[list[str], str]:
    for pattern, fmt in _SEPARATORS:
        parts = pattern.split(line)
        if len(parts) >= 2:
            return parts, fmt
    if ";" in line:
        return line.split(";"), FORMAT_PIPE
    if ":" in line:
        return line.split(":", 1), FORMAT_COLON
    raise ValueError("expected at least email and password")


def _parse_line(line: str) -> tuple[AccountDraft, str]:
    parts, fmt = _split_fields(line)
    email = parts[0].strip()
    password = parts[1].strip() if len(parts) > 1 else ""
    if not _EMAIL_RE.match(email):
        raise ValueError("first field is not an email address")
    if not password:
        raise ValueError("password field is empty")
    draft = AccountDraft(email=email, password=password)
    if len(parts) > 2:
        _apply_second_factor(draft, " ".join(part.strip() for part in parts[2:]).strip())
    return draft, fmt


def _apply_second_factor(draft: AccountDraft, raw: str) -> None:
    """Fill the 2FA fields, raising ``ValueError`` for an unusable value."""
    value = raw.strip()
    if not value:
        return
    params = parse_otpauth(value)
    if params is not None:
        draft.totp_secret = params.secret
        draft.totp_issuer = params.issuer
        return
    if looks_like_otp_code(value):
        draft.totp_secret = re.sub(r"\s+", "", value)
        draft.totp_is_code = True
        return
    try:
        draft.totp_secret = normalize_totp_secret(value)
    except ValueError as exc:
        raise ValueError(
            "third field is neither a 6-digit code nor a base32 TOTP secret") from exc


def _parse_json(text: str, *, max_items: int) -> AccountParseResult:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return AccountParseResult(
            format=FORMAT_JSON,
            issues=[ImportIssue(line=exc.lineno, raw="", reason=f"invalid JSON: {exc.msg}")],
        )
    if isinstance(data, dict):
        data = data.get("accounts") or data.get("data") or [data]
    if not isinstance(data, list):
        return AccountParseResult(
            format=FORMAT_JSON,
            issues=[ImportIssue(line=0, raw="", reason="JSON must be an array of accounts")],
        )

    items: list[AccountDraft] = []
    issues: list[ImportIssue] = []
    seen: set[str] = set()
    for index, entry in enumerate(data, 1):
        if len(items) >= max_items:
            issues.append(ImportIssue(
                line=0, raw="",
                reason=f"stopped at the {max_items}-item limit; import the rest separately"))
            break
        try:
            draft = (
                _parse_line(entry)[0]
                if isinstance(entry, str)
                else _json_object(entry)
            )
        except ValueError as exc:
            issues.append(ImportIssue(line=index, raw=_redact_account_line(str(entry)), reason=str(exc)))
            continue
        draft.line = index
        key = draft.email.lower()
        if key in seen:
            issues.append(ImportIssue(
                line=index, raw=_redact_account_line(str(entry)), reason="duplicate account"))
            continue
        seen.add(key)
        items.append(draft)
    return AccountParseResult(format=FORMAT_JSON, items=items, issues=issues)


def _json_object(entry: Any) -> AccountDraft:
    if not isinstance(entry, dict):
        raise ValueError("expected an object or a string")
    email = str(entry.get("email") or entry.get("account") or entry.get("username") or "").strip()
    password = str(entry.get("password") or entry.get("pass") or entry.get("pwd") or "")
    if not _EMAIL_RE.match(email):
        raise ValueError("entry has no valid email field")
    if not password:
        raise ValueError("entry has no password field")
    draft = AccountDraft(
        email=email,
        password=password,
        label=str(entry.get("label") or entry.get("name") or ""),
    )
    secret = entry.get("totp") or entry.get("2fa") or entry.get("secret") or entry.get("otp")
    if isinstance(secret, str) and secret.strip():
        _apply_second_factor(draft, secret)
    return draft
