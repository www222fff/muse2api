"""Runtime configuration, loaded from environment variables (prefix ``MUSE2API_``) and ``.env``."""

from __future__ import annotations

import secrets
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DriverName = Literal["mock", "browser", "http"]
PoolStrategyName = Literal["round_robin", "lru", "affinity"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MUSE2API_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- server ---
    host: str = "127.0.0.1"
    port: int = 18610
    log_level: str = "INFO"
    public_base: str = Field(
        default="",
        description="Externally reachable base URL used when building media links. "
        "Empty means derive from the incoming request.",
    )

    # --- auth ---
    api_key: str = Field(default="", description="Bearer key for /v1/*. Auto-generated if empty.")
    admin_key: str = Field(default="", description="Bearer key for /admin/*. Falls back to api_key.")

    # --- storage ---
    data_dir: Path = Path("data")
    request_log_retention_days: float = Field(
        default=14, description="Days of /v1/* request history kept in data/requests.db.",
    )
    media_retention_days: float = Field(
        default=14, description="Days generated media files are kept in data/media. "
        "0 disables automatic cleanup.",
    )

    # --- upstream driver ---
    driver: DriverName = "mock"
    site_url: str = "https://muse.ai"

    # browser driver
    chromium_path: str = ""
    cdp_port: int = 19210
    headless: bool = True
    browser_proxy: str = Field(
        default="",
        description="Proxy for the browser only, e.g. socks5://127.0.0.1:10808 or http://10.144.1.10:8080. "
        "Python's own calls (session renewal) follow http_proxy/https_proxy instead.",
    )
    browser_profile_dir: Path | None = None
    page_ready_timeout: float = 45.0
    warm_threads: int = Field(
        default=2,
        description="Pre-started muse.ai threads kept per account. A new thread takes muse.ai "
        "20-40s to answer its first message, a started one about 5s, so a chat that opens a new "
        "thread goes into a warm one instead. Each costs one extra short message of quota. "
        "Needs MUSE2API_ACCOUNT_MAX_CONCURRENCY of at least 2; 0 disables.",
    )
    warm_prompt: str = Field(default="Hi", description="Message that starts a warm thread.")

    # --- timeouts (seconds) ---
    chat_timeout: float = 300.0
    first_token_timeout: float = 75.0
    stream_heartbeat_interval: float = Field(
        default=0.0,
        description="SSE ': keepalive' comment interval while waiting for the first "
        "stream token; 0 disables. Keeps idle clients/proxies from timing out.",
    )
    image_timeout: float = 240.0
    video_timeout: float = 600.0

    # --- account pool ---
    pool_strategy: PoolStrategyName = "affinity"
    pool_acquire_timeout: float = 60.0
    account_max_concurrency: int = 4
    account_cooldown: float = 120.0
    max_failover: int = 2

    # --- background removal (images with background="transparent") ---
    matting_model: str = Field(
        default="birefnet-general",
        description="rembg model used to cut out the subject, e.g. birefnet-general "
        "(best) or birefnet-general-lite (faster).",
    )

    # --- keepalive (session renewal) ---
    keepalive_enabled: bool = True
    keepalive_interval: float = 600

    # --- browser backend (one browser process per account, see docs/ARCHITECTURE.md) ---
    browser_backend: Literal["local", "local-fp", "ant"] = Field(
        default="local",
        description="How per-account browsers are started. 'local' keeps the single shared "
        "Chromium with one browser context per account (legacy); 'local-fp' spawns one "
        "fingerprint-chromium per account; 'ant' drives a running Ant Browser Launch API.",
    )
    ant_api_url: str = Field(
        default="http://127.0.0.1:19876",
        description="Ant Browser launch server base URL. It only listens on 127.0.0.1, so "
        "muse2api must share its network namespace.",
    )
    ant_api_key: str = ""
    ant_api_header: str = "X-Ant-Api-Key"
    ant_core_id: str = Field(
        default="", description="Ant browser kernel id used for new profiles, e.g. "
        "'core-fpchromium-150'. Empty lets Ant pick its default core.",
    )
    ant_ready_timeout: float = Field(
        default=90.0, description="Seconds to wait for /api/health and for a launched "
        "profile's DevTools endpoint to answer.",
    )
    browser_launch_args: str = Field(
        default="",
        description="Extra Chromium switches appended to every account's launch, space "
        "separated. Root Ant/Chromium deployments need '--no-sandbox "
        "--disable-dev-shm-usage'; leave empty when the browser can sandbox itself.",
    )
    fingerprint_os: str = Field(
        default="linux", description="Value passed to --fingerprint-platform when building "
        "per-account launch arguments.",
    )
    fingerprint_chromium_path: str = Field(
        default="", description="Binary used by the local-fp backend. Falls back to "
        "MUSE2API_CHROMIUM_PATH when empty.",
    )

    # --- proxy pool (1 account -> 1 proxy, never direct) ---
    proxy_pool_enabled: bool = True
    proxy_strategy: Literal["priority", "round_robin", "random"] = "priority"
    proxy_health_interval: float = Field(
        default=300.0, description="Seconds between background proxy health checks; 0 disables.",
    )
    proxy_health_url: str = "http://cp.cloudflare.com/generate_204"
    proxy_connect_timeout: float = 10.0
    proxy_timeout: float = 15.0
    ip_echo_url: str = Field(
        default="https://api.ipify.org?format=json",
        description="Endpoint used to learn the exit IP an account's proxy really uses.",
    )
    allow_direct_egress: bool = Field(
        default=False,
        description="Debug only. When true an account without a usable proxy may talk to "
        "muse.ai directly, which leaks the host IP and defeats account isolation.",
    )
    proxy_require_binding: bool = Field(
        default=False,
        description="Strict 1:1 mode. When true an account with no proxy binding is "
        "refused instead of served from the host IP, even while the pool is still empty. "
        "Turn it on once every account carries its own proxy.",
    )

    # --- account login tasks ---
    login_concurrency: int = Field(default=2, description="Browser logins run at the same time.")
    login_timeout: float = Field(default=300.0, gt=0, description="Per-login wall clock budget.")
    import_max_lines: int = Field(default=2000, description="Paste-import size limit.")

    @model_validator(mode="after")
    def _validate_strict_proxy_settings(self) -> Settings:
        if self.proxy_require_binding and (
            not self.proxy_pool_enabled or self.allow_direct_egress
            or self.driver != "browser" or self.browser_backend == "local"
        ):
            raise ValueError("strict proxy binding requires an isolated browser backend, "
                             "an enabled proxy pool and direct egress disabled")
        return self

    @property
    def extra_launch_args(self) -> list[str]:
        """``browser_launch_args`` split into switches, order preserved."""
        return [arg for arg in self.browser_launch_args.split() if arg]

    @property
    def proxies_file(self) -> Path:
        return self.data_dir / "proxies.json"

    @property
    def credentials_file(self) -> Path:
        return self.data_dir / "credentials.json"

    @property
    def ant_profiles_file(self) -> Path:
        return self.data_dir / "environments.json"

    @field_validator("browser_profile_dir", mode="before")
    @classmethod
    def _blank_profile_dir_is_unset(cls, value: object) -> object:
        """``.env.example`` ships ``MUSE2API_BROWSER_PROFILE_DIR=``; ``Path("")`` would be the
        working directory, so Chrome would scatter its profile across the repo root."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def accounts_file(self) -> Path:
        return self.data_dir / "accounts.json"

    @property
    def tasks_file(self) -> Path:
        return self.data_dir / "tasks.json"

    @property
    def key_file(self) -> Path:
        return self.data_dir / "api_key"

    @property
    def keys_file(self) -> Path:
        return self.data_dir / "keys.json"

    @property
    def requests_db(self) -> Path:
        return self.data_dir / "requests.db"

    @property
    def profile_dir(self) -> Path:
        return self.browser_profile_dir or (self.data_dir / "browser-profile")

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.media_dir):
            d.mkdir(parents=True, exist_ok=True)

    def resolve_api_key(self) -> str:
        """Return the configured key, or load/generate a persistent one under ``data_dir``."""
        if self.api_key:
            return self.api_key
        self.ensure_dirs()
        if self.key_file.is_file():
            key = self.key_file.read_text(encoding="utf-8").strip()
            if key:
                self.api_key = key
                return key
        key = "m2a-" + secrets.token_urlsafe(24)
        self.key_file.write_text(key + "\n", encoding="utf-8")
        self.key_file.chmod(0o600)
        self.api_key = key
        return key

    @property
    def effective_admin_key(self) -> str:
        return self.admin_key or self.api_key


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
