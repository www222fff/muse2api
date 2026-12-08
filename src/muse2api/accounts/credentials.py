"""Account credentials (password + TOTP seed) and the codes derived from them.

Two concerns share one trust boundary here: the on-disk credential record
(:class:`Credentials` / :class:`JsonCredentialStore`) and the one-time codes
(:func:`totp_code`, :func:`generate_for_login`). Plaintext passwords and seeds
are write-only material: ``repr``, ``public_view`` and every error message are
built from masked values, and the store only ever persists through an atomic
``0600`` file.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

import pyotp

__all__ = [
    "Credentials",
    "JsonCredentialStore",
    "ReplayError",
    "ReplayGuard",
    "codes_for",
    "current_step",
    "generate_for_login",
    "mask_secret",
    "totp_code",
]

_ALGORITHMS: dict[str, Callable[..., Any]] = {
    "SHA1": hashlib.sha1,
    "SHA256": hashlib.sha256,
    "SHA512": hashlib.sha512,
}
_BASE32_RE = re.compile(r"[A-Z2-7]+")


@dataclass(slots=True)
class Credentials:
    """One muse account: login material plus the TOTP parameters for its seed."""

    account_id: str
    email: str = ""
    password: str = ""
    totp_secret: str = ""
    totp_issuer: str = ""
    totp_digits: int = 6
    totp_period: int = 30
    totp_algorithm: str = "SHA1"  # SHA1|SHA256|SHA512
    label: str = ""
    source: str = ""  # import|manual
    last_used_step: int = 0  # anti-replay: last TOTP step consumed successfully

    def __repr__(self) -> str:
        password = "***" if self.password else ""
        return (
            "Credentials("
            f"account_id={self.account_id!r}, "
            f"email={self.email!r}, "
            f"password={password!r}, "
            f"totp_secret={mask_secret(self.totp_secret)!r}, "
            f"totp_issuer={self.totp_issuer!r}, "
            f"totp_digits={self.totp_digits}, "
            f"totp_period={self.totp_period}, "
            f"totp_algorithm={self.totp_algorithm!r}, "
            f"label={self.label!r}, "
            f"source={self.source!r}, "
            f"last_used_step={self.last_used_step})"
        )

    def __str__(self) -> str:
        return self.__repr__()

    def to_dict(self) -> dict[str, object]:
        """Plain backing representation; only the store writes this to disk."""
        return {field.name: getattr(self, field.name) for field in fields(self)}

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Credentials:
        if not isinstance(data, Mapping):
            raise ValueError("credential entry must be a JSON object")
        account_id = data.get("account_id")
        if not isinstance(account_id, str) or not account_id.strip():
            raise ValueError("credential entry is missing account_id")

        def text(key: str) -> str:
            value = data.get(key)
            return value if isinstance(value, str) else ""

        def number(key: str, default: int) -> int:
            value = data.get(key, default)
            if isinstance(value, bool):
                return default
            if isinstance(value, int):
                return value
            if isinstance(value, str):
                try:
                    return int(value)
                except ValueError:
                    return default
            return default

        return cls(
            account_id=account_id,
            email=text("email"),
            password=text("password"),
            totp_secret=text("totp_secret"),
            totp_issuer=text("totp_issuer"),
            totp_digits=number("totp_digits", 6),
            totp_period=number("totp_period", 30),
            totp_algorithm=text("totp_algorithm") or "SHA1",
            label=text("label"),
            source=text("source"),
            last_used_step=number("last_used_step", 0),
        )


def _normalize_secret(secret: str) -> str:
    """Drop whitespace/hyphens/padding and upper-case a base32 seed."""
    if not isinstance(secret, str):
        raise ValueError("TOTP secret must be a string")
    normalized = "".join(secret.split()).replace("-", "").replace("=", "").upper()
    if not normalized:
        raise ValueError("TOTP secret is empty")
    if _BASE32_RE.fullmatch(normalized) is None:
        raise ValueError("TOTP secret is not valid base32")
    return normalized


def _build_totp(secret: str, *, digits: int, period: int, algorithm: str) -> pyotp.TOTP:
    if digits < 1 or digits > 10:
        raise ValueError("TOTP digits must be between 1 and 10")
    if period < 1:
        raise ValueError("TOTP period must be at least 1 second")
    digest = _ALGORITHMS.get(algorithm.upper())
    if digest is None:
        raise ValueError("unsupported TOTP algorithm; use SHA1, SHA256 or SHA512")
    return pyotp.TOTP(secret, digits=digits, digest=digest, interval=period)


def current_step(period: int = 30, at: float | None = None) -> int:
    """Return the TOTP time-step index for ``at`` (defaults to ``time.time()``)."""
    if period < 1:
        raise ValueError("period must be at least 1 second")
    moment = time.time() if at is None else at
    return int(moment // period)


def totp_code(
    secret: str,
    *,
    at: float | None = None,
    digits: int = 6,
    period: int = 30,
    algorithm: str = "SHA1",
    window: int = 0,
) -> str:
    """Return the TOTP code for ``at`` (defaults to now).

    ``window`` is a drift tolerance measured in steps. Candidate steps are tried
    nearest-first (``0, -1, +1, -2, +2, ...``) and the first derivable code wins,
    so the normal result is always the code for the step containing ``at``.
    Steps before the Unix epoch are skipped. ``window=0`` matches
    ``pyotp.TOTP(...).at(at)`` exactly.
    """
    if window < 0:
        raise ValueError("window must not be negative")
    normalized = _normalize_secret(secret)
    totp = _build_totp(normalized, digits=digits, period=period, algorithm=algorithm)
    moment = time.time() if at is None else float(at)

    offsets = [0]
    for distance in range(1, window + 1):
        offsets.extend((-distance, distance))

    for offset in offsets:
        timestamp = moment + offset * period
        if timestamp < 0:
            continue
        try:
            return totp.at(timestamp)
        except ValueError:
            raise ValueError("cannot derive a TOTP code from the supplied secret") from None
    raise ValueError("cannot derive a TOTP code for the requested time")


def codes_for(
    secret: str,
    *,
    at: float | None = None,
    digits: int = 6,
    period: int = 30,
    algorithm: str = "SHA1",
    span: int = 1,
) -> list[tuple[int, str]]:
    """Return ``[(step, code), ...]`` for ``span`` steps on each side of ``at``.

    ``span=0`` yields only the current step; ``span=1`` yields the previous,
    current and next steps in ascending order. Intended for diagnostics and for
    checking a pasted code against neighbouring steps.
    """
    if span < 0:
        raise ValueError("span must not be negative")
    base = current_step(period, at=at)
    return [
        (
            step,
            totp_code(
                secret,
                at=step * period,
                digits=digits,
                period=period,
                algorithm=algorithm,
            ),
        )
        for step in range(base - span, base + span + 1)
        if step >= 0
    ]


def mask_secret(secret: str) -> str:
    """Mask a seed for display: empty stays empty, short seeds become stars."""
    if not secret:
        return ""
    if len(secret) <= 6:
        return "*" * len(secret)
    return f"{secret[:2]}{'*' * (len(secret) - 4)}{secret[-2:]}"


class ReplayError(RuntimeError):
    """Raised when a TOTP time step is used twice."""


def _secret_fingerprint(secret: str) -> str:
    normalized = "".join(secret.split()).replace("-", "").upper()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


class ReplayGuard:
    """In-process anti-replay: one use per (seed, time step).

    Keys are SHA-256 fingerprints of the normalized seed, so the raw seed never
    appears in guarded state, exceptions or ``repr`` output. Oldest entries are
    evicted once ``max_entries`` is exceeded.
    """

    def __init__(self, *, max_entries: int = 4096) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self._max_entries = max_entries
        self._used: OrderedDict[tuple[str, int], None] = OrderedDict()
        self._lock = threading.Lock()

    def reserve(self, secret: str, step: int) -> None:
        key = (_secret_fingerprint(secret), int(step))
        with self._lock:
            if key in self._used:
                raise ReplayError(f"TOTP step {key[1]} has already been used")
            self._used[key] = None
            self._used.move_to_end(key)
            while len(self._used) > self._max_entries:
                self._used.popitem(last=False)

    def release(self, secret: str, step: int) -> None:
        """Drop a reservation so a failed login may retry the same code."""
        with self._lock:
            self._used.pop((_secret_fingerprint(secret), int(step)), None)

    def clear(self, secret: str) -> None:
        fingerprint = _secret_fingerprint(secret)
        with self._lock:
            for key in [item for item in self._used if item[0] == fingerprint]:
                del self._used[key]


def generate_for_login(
    creds: Credentials,
    *,
    at: float | None = None,
    window: int = 1,
    replay_guard: ReplayGuard | None = None,
) -> tuple[str, int]:
    """Mint ``(code, step)`` for a login attempt and burn the step.

    Raises :class:`ReplayError` when the step is not newer than
    ``creds.last_used_step`` or when ``replay_guard`` already reserved it. The
    guard reservation is released if code derivation fails, and
    ``creds.last_used_step`` is updated only after a code was produced.
    """
    if window < 0:
        raise ValueError("window must not be negative")
    moment = time.time() if at is None else float(at)
    step = current_step(creds.totp_period, at=moment)
    if step <= creds.last_used_step:
        raise ReplayError(
            f"TOTP step {step} was already consumed (last used step {creds.last_used_step})"
        )
    if replay_guard is not None:
        replay_guard.reserve(creds.totp_secret, step)
    try:
        code = totp_code(
            creds.totp_secret,
            at=moment,
            digits=creds.totp_digits,
            period=creds.totp_period,
            algorithm=creds.totp_algorithm,
            window=window,
        )
    except ValueError:
        if replay_guard is not None:
            replay_guard.release(creds.totp_secret, step)
        raise
    creds.last_used_step = step
    return code, step


class JsonCredentialStore:
    """Atomic JSON persistence for ``data/credentials.json`` (mode ``0600``).

    Writes go to a temporary sibling, are chmodded and then moved into place with
    :func:`os.replace`. A malformed file raises ``ValueError`` naming the path
    only; the payload is never echoed in the message.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = asyncio.Lock()
        self._credentials: dict[str, Credentials] = {}

    async def load(self) -> None:
        async with self._lock:
            self._credentials = await asyncio.to_thread(self._read)

    async def all(self) -> list[Credentials]:
        async with self._lock:
            return [self._credentials[key] for key in sorted(self._credentials)]

    async def get(self, account_id: str) -> Credentials | None:
        async with self._lock:
            return self._credentials.get(account_id)

    async def upsert(self, creds: Credentials) -> None:
        async with self._lock:
            self._credentials[creds.account_id] = creds
            await self._flush_locked()

    async def delete(self, account_id: str) -> bool:
        async with self._lock:
            if self._credentials.pop(account_id, None) is None:
                return False
            await self._flush_locked()
            return True

    async def get_by_email(self, email: str) -> Credentials | None:
        target = email.strip().casefold()
        if not target:
            return None
        async with self._lock:
            for account_id in sorted(self._credentials):
                creds = self._credentials[account_id]
                if creds.email.strip().casefold() == target:
                    return creds
        return None

    def public_view(self) -> list[dict[str, object]]:
        """Admin-facing snapshot: masked password/seed, never plaintext."""
        return [
            {
                "account_id": creds.account_id,
                "email": creds.email,
                "label": creds.label,
                "source": creds.source,
                "totp_issuer": creds.totp_issuer,
                "totp_digits": creds.totp_digits,
                "totp_period": creds.totp_period,
                "totp_algorithm": creds.totp_algorithm,
                "last_used_step": creds.last_used_step,
                "has_password": bool(creds.password),
                "password": "***" if creds.password else "",
                "has_totp": bool(creds.totp_secret),
                "totp_secret": mask_secret(creds.totp_secret),
            }
            for creds in (self._credentials[key] for key in sorted(self._credentials))
        ]

    async def _flush_locked(self) -> None:
        ordered = [self._credentials[key] for key in sorted(self._credentials)]
        payload = json.dumps(
            [creds.to_dict() for creds in ordered], ensure_ascii=False, indent=2
        )
        await asyncio.to_thread(self._atomic_write, payload)

    def _read(self) -> dict[str, Credentials]:
        if not self.path.is_file():
            return {}
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        if not raw.strip():
            return {}
        try:
            payload = json.loads(raw)
            if not isinstance(payload, list):
                raise ValueError("credentials payload must be a JSON array")
            loaded: dict[str, Credentials] = {}
            for item in payload:
                if not isinstance(item, dict):
                    raise ValueError("credential entry must be a JSON object")
                creds = Credentials.from_dict(item)
                loaded[creds.account_id] = creds
            return loaded
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"invalid credentials file: {self.path}") from None

    def _atomic_write(self, payload: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=self.path.parent, prefix=".credentials.", suffix=".tmp"
        )
        tmp_path = Path(tmp)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            tmp_path.chmod(0o600)
            os.replace(tmp_path, self.path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
