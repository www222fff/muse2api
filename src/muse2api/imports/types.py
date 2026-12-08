"""Value objects shared by the paste-import parsers.

``proxy_parser`` and ``account_parser`` are pure functions over text: they never
touch the network or the store. They return these dataclasses so the admin layer
can show a preview (per-line items + per-line problems) and only persist after
the operator confirms.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import quote, unquote, urlsplit

PROXY_SCHEMES: tuple[str, ...] = ("http", "https", "socks5", "socks5h")
DEFAULT_PROXY_PROTOCOL = "http"
DEFAULT_PROXY_PRIORITY = 100
DEFAULT_TOTP_DIGITS = 6
DEFAULT_TOTP_PERIOD = 30
DEFAULT_TOTP_ALGORITHM = "SHA1"

_TOTP_ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567")
_MASK = "***"


@dataclass(slots=True)
class ImportIssue:
    """One line that could not be parsed. ``raw`` is already redacted."""

    line: int
    raw: str
    reason: str


@dataclass(slots=True)
class ProxyDraft:
    host: str
    port: int
    protocol: str = DEFAULT_PROXY_PROTOCOL
    username: str = ""
    password: str = ""
    name: str = ""
    priority: int = DEFAULT_PROXY_PRIORITY
    tags: list[str] = field(default_factory=list)
    line: int = 0

    @property
    def url(self) -> str:
        return build_proxy_url(self.protocol, self.host, self.port, self.username, self.password)

    @property
    def dedupe_key(self) -> str:
        """Same endpoint + same user is the same proxy; the password is not part of the key."""
        return f"{self.protocol}://{self.host}:{self.port}#{self.username}"

    def default_name(self) -> str:
        return self.name or f"{self.protocol}-{self.host}:{self.port}"


@dataclass(slots=True)
class AccountDraft:
    email: str
    password: str = ""
    totp_secret: str = ""
    totp_issuer: str = ""
    totp_is_code: bool = field(default=False)
    """True when the third field looked like a live 6-digit code, not a shared secret.
    A live code is used once for the login attempt and must never be persisted."""
    cookies: dict[str, str] = field(default_factory=dict)
    label: str = ""
    line: int = 0

    @property
    def has_totp(self) -> bool:
        return bool(self.totp_secret)

    @property
    def redacted(self) -> str:
        return f"{self.email}:{_MASK if self.password else ''}"


@dataclass(slots=True)
class ProxyParseResult:
    format: str
    items: list[ProxyDraft] = field(default_factory=list)
    issues: list[ImportIssue] = field(default_factory=list)


@dataclass(slots=True)
class AccountParseResult:
    format: str
    items: list[AccountDraft] = field(default_factory=list)
    issues: list[ImportIssue] = field(default_factory=list)


@dataclass(slots=True)
class OtpAuthParams:
    secret: str
    issuer: str = ""
    digits: int = DEFAULT_TOTP_DIGITS
    period: int = DEFAULT_TOTP_PERIOD
    algorithm: str = DEFAULT_TOTP_ALGORITHM


def build_proxy_url(
    protocol: str,
    host: str,
    port: int,
    username: str = "",
    password: str = "",
) -> str:
    """Render ``scheme://user:pass@host:port`` with credentials percent-encoded."""
    scheme = normalize_protocol(protocol)
    auth = ""
    if username:
        auth = quote(username, safe="")
        if password:
            auth += ":" + quote(password, safe="")
        auth += "@"
    return f"{scheme}://{auth}{host}:{port}"


def normalize_protocol(value: str | None, *, default: str = DEFAULT_PROXY_PROTOCOL) -> str:
    proto = (value or "").strip().lower()
    if not proto:
        return default
    if proto == "socks":
        return "socks5"
    if proto not in PROXY_SCHEMES:
        raise ValueError(f"unsupported proxy protocol: {value}")
    return proto


def split_proxy_url(url: str) -> ProxyDraft:
    """Parse a single ``scheme://[user:pass@]host:port`` URL into a draft.

    Raises ``ValueError`` for anything unusable so the caller can turn it into an
    ``ImportIssue`` with the original line number.
    """
    parts = urlsplit(url.strip())
    if not parts.scheme or not parts.hostname:
        raise ValueError("not a proxy URL")
    port = parts.port
    if port is None:
        raise ValueError("missing port")
    draft = ProxyDraft(
        host=parts.hostname,
        port=port,
        protocol=normalize_protocol(parts.scheme),
        username=unquote(parts.username or ""),
        password=unquote(parts.password or ""),
    )
    if not (0 < draft.port < 65536):
        raise ValueError("port out of range")
    return draft


def redact_line(raw: str, limit: int = 160) -> str:
    """Best-effort masking for logs/previews: keep the shape, hide the secrets."""
    text = raw.strip()
    text = re.sub(r"(?<=://)[^/@\s]+@", f"{_MASK}@", text)
    text = re.sub(r"\b([A-Za-z][A-Za-z0-9+.-]*://[^:\s]+):[^@\s]+@", r"\1:***@", text)
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def normalize_totp_secret(raw: str) -> str:
    """Uppercase a base32 TOTP secret and drop the grouping humans add (spaces/dashes).

    Raises ``ValueError`` when the value cannot be a base32 secret.
    """
    candidate = re.sub(r"[\s-]+", "", raw or "").upper().rstrip("=")
    if not candidate:
        raise ValueError("empty totp secret")
    if any(ch not in _TOTP_ALPHABET for ch in candidate):
        raise ValueError("totp secret is not base32")
    if not 8 <= len(candidate) <= 64:
        raise ValueError("totp secret has an implausible length")
    return candidate


def looks_like_totp_secret(raw: str) -> bool:
    try:
        normalize_totp_secret(raw)
    except ValueError:
        return False
    return True


def looks_like_otp_code(raw: str) -> bool:
    """A live 6-8 digit code (possibly grouped as ``123 456``)."""
    return bool(re.fullmatch(r"\d{3}\s?\d{3}(?:\s?\d{2})?", (raw or "").strip()))


def parse_otpauth(value: str) -> OtpAuthParams | None:
    """Parse ``otpauth://totp/Issuer:acct?secret=..&digits=..&period=..&algorithm=..``."""
    text = (value or "").strip()
    if not text.lower().startswith("otpauth://"):
        return None
    parts = urlsplit(text)
    from urllib.parse import parse_qs

    query = parse_qs(parts.query)
    secret = (query.get("secret") or [""])[0]
    try:
        secret = normalize_totp_secret(secret)
    except ValueError:
        return None
    issuer = (query.get("issuer") or [""])[0]
    if not issuer:
        path = parts.path.lstrip("/")
        if ":" in path:
            issuer = unquote(path.split(":", 1)[0])
        elif path:
            issuer = unquote(path)
    digits = _positive_int((query.get("digits") or [""])[0], DEFAULT_TOTP_DIGITS)
    period = _positive_int((query.get("period") or [""])[0], DEFAULT_TOTP_PERIOD)
    algorithm = ((query.get("algorithm") or [DEFAULT_TOTP_ALGORITHM])[0] or "SHA1").upper()
    if algorithm not in {"SHA1", "SHA256", "SHA512"}:
        algorithm = DEFAULT_TOTP_ALGORITHM
    return OtpAuthParams(
        secret=secret, issuer=issuer, digits=digits, period=period, algorithm=algorithm,
    )


def _positive_int(raw: str, default: int) -> int:
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default
