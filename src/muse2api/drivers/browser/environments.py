"""Per-account browser environments: stable, deterministic launch specs.

Every muse.ai account has to look like one distinct, self-consistent device.  This
module derives all environment knobs from ``Account.fingerprint_seed`` with pure
functions, so that:

* the same account always yields byte-identical arguments — an Ant profile is
  reconciled by ``profileName`` and a restarted browser must not drift, and
* two accounts never share a profile directory or a fingerprint seed, and at
  least one of user-agent / timezone / language differs between them.

Nothing here touches the network or the filesystem; directory creation belongs to
the launcher.  ``ensure_seed`` is the only function that writes to the account (it
freezes a fresh seed the first time an environment is built).
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ...accounts.model import Account
from ...accounts.proxies import ProxyEntry
from ...config import Settings

__all__ = [
    "LaunchSpec",
    "build_launch_spec",
    "chrome_proxy_arg",
    "ensure_seed",
    "fingerprint_args",
    "proxy_config",
    "seed_to_int",
    "user_agent_for",
]

# Chrome freezes its major version in the UA; a per-account changing version looks
# like a browser upgrade mid-session and is a fingerprint of its own.
_CHROME_VERSION = "136.0.0.0"

_PLATFORM_TOKENS: dict[str, str] = {
    "linux": "X11; Linux x86_64",
    "windows": "Windows NT 10.0; Win64; x64",
    "macos": "Macintosh; Intel Mac OS X 10_15_7",
}

# ``--fingerprint-platform-version`` is the OS build reported by navigator.userAgentData;
# macOS reports a modern build even though its UA string stays frozen at 10_15_7.
_PLATFORM_VERSIONS: dict[str, str] = {
    "linux": "6.8.0",
    "windows": "10.0.0",
    "macos": "14.6.0",
}

_PLATFORM_ALIASES: dict[str, str] = {
    "linux": "linux",
    "windows": "windows",
    "win": "windows",
    "win32": "windows",
    "win64": "windows",
    "macos": "macos",
    "mac": "macos",
    "osx": "macos",
    "darwin": "macos",
}
_FALLBACK_PLATFORM = "linux"

# Real IANA zones, chosen so ``Intl.DateTimeFormat().resolvedOptions().timeZone``
# matches the ``--timezone`` switch.  Order is part of the contract: the seed picks
# an index, so reordering changes existing accounts' environments.
_TIMEZONES: tuple[str, ...] = (
    "America/New_York",
    "America/Chicago",
    "America/Denver",
    "America/Los_Angeles",
    "America/Toronto",
    "America/Sao_Paulo",
    "Europe/London",
    "Europe/Dublin",
    "Europe/Berlin",
    "Europe/Paris",
    "Europe/Madrid",
    "Europe/Rome",
    "Europe/Amsterdam",
    "Europe/Stockholm",
    "Europe/Warsaw",
    "Asia/Tokyo",
    "Asia/Seoul",
    "Asia/Singapore",
    "Asia/Hong_Kong",
    "Asia/Taipei",
    "Australia/Sydney",
    "Pacific/Auckland",
)

# Picked independently of the timezone: a person can run a German browser from New
# York, and independent selection makes an accidental full match far less likely.
_LOCALES: tuple[str, ...] = (
    "en-US",
    "en-GB",
    "en-CA",
    "en-AU",
    "de-DE",
    "fr-FR",
    "es-ES",
    "it-IT",
    "nl-NL",
    "pt-BR",
    "ja-JP",
    "ko-KR",
    "sv-SE",
    "pl-PL",
    "zh-TW",
)

_HARDWARE_CONCURRENCY: tuple[str, ...] = ("4", "8", "12", "16")

_LAUNCH_ARGS_BASE: tuple[str, ...] = (
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-sync",
    "--disable-features=Translate",
)


@dataclass(slots=True, frozen=True)
class LaunchSpec:
    """Everything a launcher (local-fp or Ant) needs to start one account's browser."""

    account_id: str
    profile_name: str
    user_data_dir: str
    fingerprint_seed: int
    fingerprint_args: list[str]
    launch_args: list[str]
    proxy_url: str | None
    proxy_mode: str
    proxy_config: dict[str, str | int] | None
    start_urls: list[str]
    timezone: str
    locale: str
    user_agent: str


def _pick(seed: int, salt: str, options: Sequence[str]) -> str:
    """Deterministic, salt-separated choice from ``options``."""
    digest = hashlib.sha256(f"{seed}:{salt}".encode()).digest()
    return options[int.from_bytes(digest[:8], "big") % len(options)]


def _platform_name(os_name: str) -> str:
    return _PLATFORM_ALIASES.get(os_name.strip().lower(), _FALLBACK_PLATFORM)


def _user_data_dir(settings: Settings, account_id: str) -> str:
    base = Path(settings.profile_dir).expanduser()
    if not base.is_absolute():
        base = Path.cwd() / base
    return str(base / "accounts" / account_id)


def ensure_seed(account: Account) -> str:
    """Return the account's frozen seed, generating and storing one if absent.

    This is the only place that writes to ``account``; callers get a stable 24-hex
    seed on every subsequent call.
    """
    seed = (account.fingerprint_seed or "").strip()
    if seed:
        return seed
    seed = secrets.token_hex(12)
    account.fingerprint_seed = seed
    return seed


def seed_to_int(seed: str) -> int:
    """Map a seed string to a stable positive 32-bit integer."""
    digest = hashlib.sha256(seed.strip().encode("utf-8")).hexdigest()
    # Maps exactly 2**32 values; ``or 1`` keeps the contract "positive" for the
    # one-in-four-billion all-zero prefix.
    return int(digest[:8], 16) or 1


def fingerprint_args(seed: int, settings: Settings) -> list[str]:
    """fingerprint-chromium switches for ``seed``.

    Proxy-dependent switches (``--disable-non-proxied-udp``) are added by
    :func:`build_launch_spec`, because this function does not know about egress.
    """
    platform = _platform_name(settings.fingerprint_os)
    return [
        f"--fingerprint={seed}",
        "--fingerprint-brand=Chrome",
        f"--fingerprint-platform={platform}",
        f"--fingerprint-platform-version={_PLATFORM_VERSIONS[platform]}",
        f"--fingerprint-hardware-concurrency={_pick(seed, 'cpu', _HARDWARE_CONCURRENCY)}",
        "--fingerprint-canvas-image-data-noise",
        "--fingerprinting-canvas-image-data-noise",
        "--fingerprinting-client-rects-noise",
    ]


def proxy_config(entry: ProxyEntry | None) -> dict[str, str | int] | None:
    """Ant's ``proxyConfig`` object, or ``None`` for a deliberate direct connection."""
    if entry is None:
        return None
    kind = "socks5" if entry.protocol.startswith("socks") else "http"
    return {
        "type": kind,
        "host": entry.host,
        "port": entry.port,
        "username": entry.username,
        "password": entry.password,
    }


def chrome_proxy_arg(entry: ProxyEntry | None) -> str | None:
    """Chromium's ``--proxy-server`` switch, credentials included."""
    if entry is None:
        return None
    return f"--proxy-server={entry.url}"


def user_agent_for(seed: int, os_name: str) -> str:
    """A UA whose platform token matches ``--fingerprint-platform``.

    ``seed`` is part of the signature so the UA stays part of the seeded contract;
    the version itself is frozen (see ``_CHROME_VERSION``) to avoid upgrade-like
    drift, which means the same OS always yields the same UA.
    """
    token = _PLATFORM_TOKENS[_platform_name(os_name)]
    return (
        f"Mozilla/5.0 ({token}) AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{_CHROME_VERSION} Safari/537.36"
    )


def build_launch_spec(
    account: Account,
    settings: Settings,
    *,
    proxy: ProxyEntry | None = None,
    login: bool = True,
) -> LaunchSpec:
    """Build the immutable launch description for one account.

    Deterministic for a given ``(account.id, fingerprint_seed, settings, proxy)``
    tuple; ``login`` only changes ``start_urls``.  When the account has no seed yet,
    :func:`ensure_seed` freezes a new one on the account.
    """
    seed = seed_to_int(ensure_seed(account))
    timezone = _pick(seed, "timezone", _TIMEZONES)
    locale = _pick(seed, "locale", _LOCALES)

    fingerprint = fingerprint_args(seed, settings)
    launch = [
        *_LAUNCH_ARGS_BASE,
        f"--lang={locale}",
        f"--timezone={timezone}",
    ]
    launch.extend(arg for arg in settings.extra_launch_args if arg not in launch)
    if proxy is not None:
        # Without a proxy this switch only adds a useless command-line marker; with
        # one it blocks WebRTC from leaking the host IP around the tunnel.
        fingerprint.append("--disable-non-proxied-udp")
        launch.append("--disable-non-proxied-udp")

    start_urls = [f"{settings.site_url.rstrip('/')}/login"] if login else []

    return LaunchSpec(
        account_id=account.id,
        profile_name=f"muse2api-{account.id}",
        user_data_dir=_user_data_dir(settings, account.id),
        fingerprint_seed=seed,
        fingerprint_args=fingerprint,
        launch_args=launch,
        proxy_url=proxy.url if proxy is not None else None,
        proxy_mode="custom" if proxy is not None else "none",
        proxy_config=proxy_config(proxy),
        start_urls=start_urls,
        timezone=timezone,
        locale=locale,
        user_agent=user_agent_for(seed, settings.fingerprint_os),
    )
