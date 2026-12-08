"""OpenAI-compatible request schemas. Unknown fields are accepted and ignored so that
clients sending newer parameters keep working."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _Lenient(BaseModel):
    model_config = ConfigDict(extra="allow")


class ChatMessage(_Lenient):
    role: str
    content: str | list[dict[str, Any]] | None = None
    name: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None


class ChatCompletionRequest(_Lenient):
    model: str | None = None
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False
    stream_options: dict[str, Any] | None = None
    user: str | None = None
    # Accepted for compatibility; muse.ai does not expose sampling or tool controls.
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: Any = None


class ImageGenerationRequest(_Lenient):
    prompt: str = Field(min_length=1)
    model: str | None = None
    n: int = Field(default=1, ge=1, le=4)
    size: str | None = None
    response_format: Literal["url", "b64_json"] = "url"
    # Same values as OpenAI gpt-image-1. "transparent" cuts the subject out locally
    # and returns an RGBA PNG; "auto"/"opaque" leave the image as generated.
    background: Literal["auto", "opaque", "transparent"] | None = None
    image: str | list[str] | None = Field(
        default=None, description="Reference image(s) as data URL, http(s) URL or base64 (max 4)")
    # A sync call can outlive a proxy's timeout (Cloudflare cuts at ~100 s with 524), so
    # "async": true returns a task to poll at GET /v1/images/generations/{task_id}.
    async_: bool = Field(default=False, alias="async")
    user: str | None = None


class VideoCreateRequest(_Lenient):
    prompt: str = Field(min_length=1)
    model: str | None = None
    size: str | None = None
    duration: int | None = Field(default=None, ge=1, le=60)
    seconds: int | None = Field(default=None, ge=1, le=60)
    image: str | None = Field(default=None, description="First frame as data URL or http(s) URL")
    input_reference: str | None = None


AccountCookies = dict[str, str] | str | list[dict[str, Any]]


class AccountCreate(BaseModel):
    label: str = ""
    # Three accepted formats (TODO D1):
    #   1. dict {"name": "value"}
    #   2. raw "Cookie" request header string "a=1; b=2"
    #   3. list of cookie-export entries (e.g. EditThisCookie):
    #      [{"name": ..., "value": ..., "expirationDate": ...}, ...]
    cookies: AccountCookies
    cookie_expires: dict[str, int] = Field(default_factory=dict)
    enabled: bool = True


class AccountDraftCreate(BaseModel):
    label: str = Field(min_length=1, max_length=120)


class AccountsImportRequest(BaseModel):
    """Bulk cookie import: every entry is validated like AccountCreate; entries that
    fail are reported individually without aborting the batch."""
    accounts: list[AccountCreate] = Field(min_length=1)


class AccountUpdate(BaseModel):
    label: str | None = None
    enabled: bool | None = None
    cookies: AccountCookies | None = None
    cookie_expires: dict[str, int] | None = None


class KeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    note: str = Field(default="", max_length=500)


class KeyUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=500)
    revoked: bool | None = None


# ---------------------------------------------------------------- proxy pool
MASKED_PASSWORD = "***"
"""The value ``ProxyUpdate.password`` carries to mean "keep the stored secret"."""


class ProxyCreate(BaseModel):
    """One manually added proxy. ``url`` accepts ``scheme://user:pass@host:port`` or ``host:port``."""

    name: str = Field(default="", max_length=200)
    url: str = Field(min_length=1, description="scheme://user:pass@host:port or host:port")
    priority: int = Field(default=100, description="Lower is tried first.")
    tags: list[str] = Field(default_factory=list)
    max_accounts: int = Field(default=1, ge=1, description="1 = exclusive to one account.")
    health_check_url: str = ""
    enabled: bool = True


class ProxyUpdate(BaseModel):
    """Full-optional proxy patch. ``password`` set to ``"***"`` keeps the stored one."""

    name: str | None = Field(default=None, max_length=200)
    url: str | None = Field(
        default=None, description="Replaces protocol/host/port and, unless overridden, the credentials.",
    )
    username: str | None = None
    password: str | None = None
    priority: int | None = None
    tags: list[str] | None = None
    max_accounts: int | None = Field(default=None, ge=1)
    health_check_url: str | None = None
    enabled: bool | None = None


class ProxyCheckRequest(BaseModel):
    ids: list[str] | None = Field(default=None, description="Proxy ids; empty means all of them.")
    probe_ip: bool = False


class ProxyBindRequest(BaseModel):
    """``proxy_id=None`` unbinds; any other value binds that proxy to the account."""

    proxy_id: str | None = None


class ImportPreview(BaseModel):
    kind: Literal["proxy", "account"] = "proxy"
    text: str = Field(min_length=1)
    default_protocol: str = "http"
    name_prefix: str = "pool"


class ImportCommit(BaseModel):
    """Re-parses ``text`` server-side; clients never send credentials back."""

    kind: Literal["proxy", "account"] = "proxy"
    text: str = Field(min_length=1)
    include: list[int] | None = Field(default=None, description="Item indexes to keep; null = all.")
    on_conflict: Literal["skip", "update"] = "skip"
    auto_bind: bool = False
    default_protocol: str = "http"
    name_prefix: str = "pool"
    priority: int | None = Field(default=None, description="Overrides the parsed priority.")
    tags: list[str] = Field(default_factory=list)


class ProxyImportCommit(ImportCommit):
    """Proxy-only shortcut for ``POST /admin/import/commit``; ``kind`` is implied."""

    kind: Literal["proxy"] = "proxy"

class LoginRequest(BaseModel):
    """A login task: ``credentials`` fills email/password (+TOTP); ``manual`` only opens the page."""

    mode: Literal["credentials", "manual"] = "manual"
