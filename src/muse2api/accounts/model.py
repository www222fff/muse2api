from __future__ import annotations

import time
import uuid
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class AccountStatus(str, Enum):
    PENDING = "pending"
    ACTIVE = "active"
    COOLING = "cooling"
    """Temporarily unavailable (quota exhausted or transient errors); returns after cooldown."""
    INVALID = "invalid"
    """Session rejected by upstream; needs fresh cookies."""


def _now() -> float:
    return time.time()


class Account(BaseModel):
    id: str = Field(default_factory=lambda: "acc_" + uuid.uuid4().hex[:10])
    label: str = ""
    enabled: bool = True
    status: AccountStatus = AccountStatus.ACTIVE

    cookies: dict[str, str] = Field(default_factory=dict)
    cookie_expires: dict[str, int] = Field(
        default_factory=dict, description="cookie name -> unix expiry seconds",
    )

    created_at: float = Field(default_factory=_now)
    last_used_at: float = 0.0
    cooldown_until: float = 0.0
    session_checked_at: float | None = None
    last_error: str | None = None
    success_count: int = 0
    fail_count: int = 0

    # --- per-account environment (isolation: one proxy, one browser profile) ---
    proxy_id: str | None = Field(
        default=None,
        description="Exclusive proxy binding. ProxyPool owns the authoritative table; "
        "this field is the projection shown to operators.",
    )
    ant_profile_id: str | None = Field(
        default=None, description="Ant Browser profile (or local profile dir) for this account.",
    )
    fingerprint_seed: str | None = Field(
        default=None, description="Frozen when the environment is created; drives UA/canvas/"
        "timezone noise so the same account always looks like the same device.",
    )
    exit_ip: str | None = Field(
        default=None, description="Exit IP last observed through this account's proxy.",
    )
    session_proxy_route: tuple[str, str] | None = None
    login_state: str = Field(
        default="idle",
        description="idle|queued|launching|awaiting_2fa|awaiting_human|capturing|ok|failed",
    )
    login_error: str | None = None
    login_at: float | None = None

    meta: dict[str, Any] = Field(
        default_factory=dict, description="Driver-specific data such as quota snapshots or vm ids",
    )

    @property
    def has_proxy(self) -> bool:
        return bool(self.proxy_id)

    def is_available(self, now: float | None = None) -> bool:
        if not self.is_schedulable:
            return False
        if self.status == AccountStatus.COOLING:
            return (now or _now()) >= self.cooldown_until
        return True

    @property
    def is_schedulable(self) -> bool:
        return (
            self.enabled and self.status in (AccountStatus.ACTIVE, AccountStatus.COOLING)
            and self.login_state not in ("queued", "running", "awaiting_human")
        )

    def public(self) -> dict[str, Any]:
        """Serialisable view with cookie values masked."""
        data = self.model_dump(mode="json")
        data.pop("session_proxy_route")
        data["cookies"] = dict.fromkeys(self.cookies, "***")
        known_errors = {"missing_session_cookies", "session_check_unavailable", "session_not_confirmed",
                        "upstream_auth_failed", "upstream_quota_exhausted", "upstream_timeout",
                        "upstream_error", "upstream_refused", "request_failed"}
        if self.last_error and self.last_error not in known_errors:
            data["last_error"] = ("upstream_auth_failed" if self.status == AccountStatus.INVALID
                                  else "request_failed")
        return data
