"""Per-account proxy pool with strict 1:1 isolation.

Strict mode admits only a healthy, verified exit assigned to one account.

Persisted at ``data/proxies.json`` (0600: it contains proxy passwords).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import random
import tempfile
import time
import uuid
from ipaddress import ip_address
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field, field_validator

from ..errors import ProxyConflict, ProxyNotFound, ProxyPoolExhausted, ProxyUnavailable
from ..imports.types import build_proxy_url, normalize_protocol
from .model import Account

log = logging.getLogger(__name__)

Protocol = Literal["http", "https", "socks5", "socks5h"]


def _now() -> float:
    return time.time()


def parse_exit_ip(body: str) -> str | None:
    try:
        text = body.strip()
        if text.startswith("{"):
            data = json.loads(text)
            value = data.get("ip") or data.get("origin")
        else:
            value = next(iter(text.splitlines()), "")
        if not isinstance(value, str):
            return None
        address = ip_address(value.strip())
        return str(getattr(address, "ipv4_mapped", None) or address)
    except (ValueError, AttributeError):
        return None


class ProxyEntry(BaseModel):
    """One upstream proxy. Mirrors Antigravity-Manager's ``ProxyEntry``."""

    id: str = Field(default_factory=lambda: "px_" + uuid.uuid4().hex[:10])
    name: str = ""
    protocol: Protocol = "http"
    host: str
    port: int = Field(ge=1, le=65535)
    username: str = ""
    password: str = ""
    enabled: bool = True
    priority: int = Field(default=100, description="Lower is tried first.")
    tags: list[str] = Field(default_factory=list)
    max_accounts: int = Field(
        default=1, ge=1, description="How many accounts may share this proxy. 1 = exclusive.",
    )
    health_check_url: str = ""
    last_check_at: float = 0.0
    is_healthy: bool = True
    latency_ms: float | None = None
    last_error: str | None = None
    exit_ip: str | None = None
    connection_revision: str = Field(default_factory=lambda: uuid.uuid4().hex)
    source: str = "manual"
    created_at: float = Field(default_factory=_now)

    @field_validator("protocol", mode="before")
    @classmethod
    def _normalise_protocol(cls, value: object) -> object:
        if isinstance(value, str):
            try:
                return normalize_protocol(value)
            except ValueError:
                return "http"
        return value

    @property
    def url(self) -> str:
        """Full URL including credentials, for httpx and Chromium."""
        return build_proxy_url(self.protocol, self.host, self.port, self.username, self.password)

    @property
    def display_url(self) -> str:
        return build_proxy_url(self.protocol, self.host, self.port)

    @property
    def usable(self) -> bool:
        return self.enabled and self.is_healthy

    @property
    def route(self) -> tuple[str, str]:
        return self.id, self.connection_revision

    def public(self) -> dict[str, Any]:
        """Serialisable view with the password masked; safe for the dashboard."""
        data = self.model_dump(mode="json")
        data.pop("connection_revision")
        data["url"] = self.display_url
        data["password"] = "***" if self.password else ""
        data["has_auth"] = bool(self.username or self.password)
        return data


class ProxyPoolConfig(BaseModel):
    version: int = 1
    proxies: list[ProxyEntry] = Field(default_factory=list)
    bindings: dict[str, str] = Field(
        default_factory=dict, description="account id -> proxy id (exclusive 1:1)",
    )


class JsonProxyStore:
    """Atomic JSON persistence for the pool; same discipline as ``accounts/store.py``."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = asyncio.Lock()

    async def load(self) -> ProxyPoolConfig:
        if not self.path.is_file():
            return ProxyPoolConfig()
        raw = await asyncio.to_thread(self.path.read_text, encoding="utf-8")
        if not raw.strip():
            return ProxyPoolConfig()
        try:
            return ProxyPoolConfig.model_validate_json(raw)
        except ValueError as exc:
            message = f"proxies file is corrupt: {self.path.name}"
            raise ValueError(message) from exc

    async def save(self, config: ProxyPoolConfig) -> None:
        payload = config.model_dump_json(indent=2)
        async with self._lock:
            await asyncio.to_thread(self._atomic_write, payload)

    def _atomic_write(self, payload: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".proxies.", suffix=".tmp")
        tmp_path = Path(tmp)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
            tmp_path.chmod(0o600)
            tmp_path.replace(self.path)
        except BaseException:
            if tmp_path.exists():
                tmp_path.unlink()
            raise


class ProxyPool:
    """In-memory pool with JSON persistence, health tracking and account bindings."""

    def __init__(
        self,
        store: JsonProxyStore,
        *,
        health_url: str = "http://cp.cloudflare.com/generate_204",
        ip_echo_url: str = "https://api.ipify.org?format=json",
        connect_timeout: float = 10.0,
        timeout: float = 15.0,
        strategy: str = "priority",
        health_interval: float = 0.0,
        check_concurrency: int = 20,
        strict: bool = False,
    ) -> None:
        self._store = store
        self._health_url = health_url
        self._ip_echo_url = ip_echo_url
        self._connect_timeout = connect_timeout
        self._timeout = timeout
        self._strategy = strategy
        self._health_interval = health_interval
        self._check_concurrency = check_concurrency
        self._strict = strict
        self._config = ProxyPoolConfig()
        self._lock = asyncio.Lock()
        self._rr_index = 0
        self._worker: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()

    # --- lifecycle -----------------------------------------------------------
    async def load(self) -> None:
        self._config = await self._store.load()

    async def save(self) -> None:
        await self._store.save(self._config)

    async def reconcile(self, accounts: list[Any]) -> None:
        """Adopt ``account.proxy_id`` written before the pool file existed.

        The account field is a projection for the dashboard; this makes the pool the
        authoritative binding table without losing bindings made by older builds.
        """
        changed = False
        known = {entry.id for entry in self._config.proxies}
        for account in accounts:
            proxy_id = getattr(account, "proxy_id", None)
            account_id = getattr(account, "id", None)
            if not (proxy_id and account_id):
                continue
            if proxy_id not in known:
                continue
            if account_id in self._config.bindings:
                continue
            if proxy_id in self._config.bindings.values():
                continue
            self._config.bindings[account_id] = proxy_id
            changed = True
        if changed:
            await self.save()

    async def start_health_worker(self) -> None:
        if self._health_interval <= 0 or self._worker is not None:
            return
        self._stopping.clear()
        self._worker = asyncio.create_task(self._health_loop(), name="proxy-health")

    async def stop(self) -> None:
        self._stopping.set()
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await worker

    # --- CRUD ----------------------------------------------------------------
    def all(self) -> list[ProxyEntry]:
        return list(self._config.proxies)

    def get(self, proxy_id: str) -> ProxyEntry:
        for entry in self._config.proxies:
            if entry.id == proxy_id:
                return entry
        raise ProxyNotFound(f"proxy not found: {proxy_id}")

    def find_by_url(self, url: str) -> ProxyEntry | None:
        target = url.strip()
        for entry in self._config.proxies:
            if entry.url == target or entry.display_url == target:
                return entry
        return None

    async def add(self, entry: ProxyEntry) -> ProxyEntry:
        async with self._lock:
            existing = self.find_by_url(entry.url)
            if existing is not None:
                return existing
            self._config.proxies.append(entry)
        await self.save()
        return entry

    async def add_many(self, entries: list[ProxyEntry]) -> list[ProxyEntry]:
        added: list[ProxyEntry] = []
        async with self._lock:
            for entry in entries:
                existing = self.find_by_url(entry.url)
                if existing is not None:
                    added.append(existing)
                    continue
                self._config.proxies.append(entry)
                added.append(entry)
        await self.save()
        return added

    async def update(self, proxy_id: str, **changes: Any) -> ProxyEntry:
        allowed = {
            "name", "protocol", "host", "port", "username", "password", "enabled",
            "priority", "tags", "max_accounts", "health_check_url",
        }
        unknown = set(changes) - allowed
        if unknown:
            raise ValueError(f"unsupported proxy field(s): {', '.join(sorted(unknown))}")
        async with self._lock:
            current = self.get(proxy_id)
            data = current.model_dump()
            data.update({key: value for key, value in changes.items() if value is not None})
            entry = ProxyEntry.model_validate(data)
            if entry.max_accounts < len(self.accounts_on(proxy_id)):
                raise ProxyConflict("max_accounts is below the number of existing bindings")
            if entry.url != current.url or entry.enabled != current.enabled:
                entry.connection_revision = uuid.uuid4().hex
                entry.exit_ip = None
                entry.last_check_at = 0
                entry.latency_ms = None
                entry.last_error = None
                entry.is_healthy = True
            self._config.proxies[self._config.proxies.index(current)] = entry
            await self.save()
        return entry

    async def remove(self, proxy_id: str, *, force: bool = False) -> list[str]:
        """Delete a proxy. Returns the account ids that were unbound."""
        entry = self.get(proxy_id)
        del entry
        async with self._lock:
            bound = [aid for aid, pid in self._config.bindings.items() if pid == proxy_id]
            if bound and not force:
                raise ProxyConflict(
                    f"proxy is bound to {len(bound)} account(s); unbind them first",
                )
            for account_id in bound:
                self._config.bindings.pop(account_id, None)
            self._config.proxies = [p for p in self._config.proxies if p.id != proxy_id]
        await self.save()
        return bound

    # --- bindings ------------------------------------------------------------
    def bound_proxy_id(self, account_id: str) -> str | None:
        return self._config.bindings.get(account_id)

    def accounts_on(self, proxy_id: str) -> list[str]:
        return [aid for aid, pid in self._config.bindings.items() if pid == proxy_id]

    async def bind(self, account_id: str, proxy_id: str) -> ProxyEntry:
        async with self._lock:
            return await self._bind(account_id, self.get(proxy_id))

    async def _bind(self, account_id: str, entry: ProxyEntry) -> ProxyEntry:
        if not entry.enabled:
            raise ProxyConflict("proxy is disabled")
        limit = 1 if self._strict else entry.max_accounts
        others = [aid for aid in self.accounts_on(entry.id) if aid != account_id]
        if len(others) >= limit:
            raise ProxyConflict(f"proxy already serves {len(others)} account(s) (max {limit})")
        if self._strict and (not entry.usable or not entry.exit_ip
                             or self._exit_conflicts(entry, account_id)):
            raise ProxyConflict("proxy requires an available, verified and exclusive exit IP")
        if self.bound_proxy_id(account_id) != entry.id:
            self._config.bindings[account_id] = entry.id
            await self.save()
        return entry

    async def unbind(self, account_id: str) -> str | None:
        async with self._lock:
            removed = self._config.bindings.pop(account_id, None)
        if removed is not None:
            await self.save()
        return removed

    async def assign(self, account_id: str) -> ProxyEntry:
        """Bind the best free healthy proxy to an account (idempotent)."""
        async with self._lock:
            if self.bound_proxy_id(account_id):
                return self.resolve(account_id) if self._strict else self.get(
                    self._config.bindings[account_id],
                )
            candidates = self._free_candidates()
            if not candidates:
                raise ProxyPoolExhausted("no free healthy proxy available")
            return await self._bind(account_id, self._pick(candidates))

    async def assign_pending(
        self, account_ids: list[str], preferred: list[str],
    ) -> dict[str, str]:
        """Pair pending accounts only when the free routes form an exact match."""
        async with self._lock:
            pending = [aid for aid in account_ids if aid not in self._config.bindings]
            free = {entry.id: entry for entry in self._free_candidates()}
            ordered = [free[pid] for pid in dict.fromkeys([*preferred, *free]) if pid in free]
            if self._strict:
                seen: set[str | None] = set()
                unique = []
                for entry in ordered:
                    if entry.exit_ip not in seen:
                        seen.add(entry.exit_ip)
                        unique.append(entry)
                ordered = unique
            if not pending or len(pending) != len(ordered):
                return {}
            pairs = {aid: entry.id for aid, entry in zip(pending, ordered, strict=True)}
            self._config.bindings.update(pairs)
            await self.save()
            return pairs

    def resolve(self, account_id: str) -> ProxyEntry:
        """The proxy an account must use. Raises instead of returning ``None``."""
        proxy_id = self.bound_proxy_id(account_id)
        if not proxy_id:
            raise ProxyUnavailable(f"account {account_id} has no proxy bound")
        try:
            entry = self.get(proxy_id)
        except ProxyNotFound as exc:
            raise ProxyUnavailable(f"account {account_id} points at a missing proxy") from exc
        if not entry.enabled:
            raise ProxyUnavailable(f"proxy {entry.name or entry.id} is disabled")
        if not entry.is_healthy:
            reason = entry.last_error or "health check failed"
            raise ProxyUnavailable(f"proxy {entry.name or entry.id} is unhealthy: {reason}")
        if self._strict and (not entry.exit_ip or self._exit_conflicts(entry, account_id)):
            raise ProxyUnavailable("proxy requires an available, verified and exclusive exit IP")
        return entry

    def _exit_conflicts(self, entry: ProxyEntry, account_id: str | None = None) -> bool:
        peers = {proxy_id for aid, proxy_id in self._config.bindings.items() if aid != account_id}
        return entry.id in peers or any(
            other.id in peers and other.exit_ip == entry.exit_ip for other in self._config.proxies
        )

    def serves(self, account: Account) -> bool:
        try:
            return self.resolve(account.id).route == account.session_proxy_route
        except ProxyUnavailable:
            return False

    def resolve_optional(self, account_id: str) -> ProxyEntry | None:
        """Proxy for callers that may fall back (only allowed when explicitly configured)."""
        try:
            return self.resolve(account_id)
        except ProxyUnavailable:
            return None

    def _free_candidates(self) -> list[ProxyEntry]:
        free: list[ProxyEntry] = []
        for entry in self._config.proxies:
            if not entry.usable:
                continue
            if self._strict and (not entry.exit_ip or self._exit_conflicts(entry)):
                continue
            if len(self.accounts_on(entry.id)) >= entry.max_accounts:
                continue
            free.append(entry)
        return free

    def _pick(self, candidates: list[ProxyEntry]) -> ProxyEntry:
        if self._strategy == "random":
            return random.choice(candidates)
        if self._strategy == "round_robin":
            entry = candidates[self._rr_index % len(candidates)]
            self._rr_index += 1
            return entry
        return min(candidates, key=lambda e: (e.priority, e.latency_ms or 1e9))

    # --- health --------------------------------------------------------------
    def _client(self, entry: ProxyEntry) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            proxy=entry.url,
            trust_env=False,
            timeout=httpx.Timeout(self._timeout, connect=self._connect_timeout),
            follow_redirects=False,
        )

    async def check_one(self, entry: ProxyEntry, *, probe_ip: bool = False) -> ProxyEntry:
        current = entry
        revision = current.connection_revision
        entry = entry.model_copy()
        url = entry.health_check_url or self._health_url
        started = time.perf_counter()
        try:
            async with self._client(entry) as client:
                resp = await client.get(url)
            entry.latency_ms = round((time.perf_counter() - started) * 1000, 1)
            if resp.status_code == 407:
                self._mark_bad(entry, "proxy requires authentication")
            elif resp.status_code >= 500:
                self._mark_bad(entry, f"health endpoint HTTP {resp.status_code}")
            else:
                self._mark_ok(entry)
        except httpx.HTTPError as exc:
            self._mark_bad(entry, type(exc).__name__)
        entry.last_check_at = _now()
        if probe_ip or self._strict:
            if entry.is_healthy:
                observed = await self.probe_exit_ip(entry)
                if observed is None and self._strict:
                    self._mark_bad(entry, "exit IP could not be verified")
                elif observed is not None:
                    if current.exit_ip is not None and observed != current.exit_ip:
                        entry.connection_revision = uuid.uuid4().hex
                    entry.exit_ip = observed
        async with self._lock:
            if current.connection_revision != revision or current.last_check_at > entry.last_check_at:
                return current
            for field in ("is_healthy", "last_error", "last_check_at", "latency_ms",
                          "exit_ip", "connection_revision"):
                setattr(current, field, getattr(entry, field))
        return current

    async def probe_exit_ip(self, entry: ProxyEntry) -> str | None:
        try:
            async with self._client(entry) as client:
                resp = await client.get(self._ip_echo_url)
            if resp.status_code >= 400:
                return None
            return parse_exit_ip(resp.text)
        except httpx.HTTPError:
            return None

    def _mark_ok(self, entry: ProxyEntry) -> None:
        entry.is_healthy = True
        entry.last_error = None

    def _mark_bad(self, entry: ProxyEntry, reason: str) -> None:
        entry.is_healthy = False
        entry.last_error = reason

    async def check(self, ids: list[str] | None = None, *, probe_ip: bool = False) -> dict[str, Any]:
        targets = [self.get(pid) for pid in ids] if ids else list(self._config.proxies)
        if not targets:
            return {"checked": 0, "healthy": 0}
        semaphore = asyncio.Semaphore(self._check_concurrency)

        async def run(entry: ProxyEntry) -> None:
            async with semaphore:
                await self.check_one(entry, probe_ip=probe_ip)

        await asyncio.gather(*(run(entry) for entry in targets))
        await self.save()
        healthy = sum(1 for entry in targets if entry.is_healthy)
        return {"checked": len(targets), "healthy": healthy}

    async def _health_loop(self) -> None:
        while not self._stopping.is_set():
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self._health_interval)
                return
            except asyncio.TimeoutError:
                pass
            try:
                await self.check()
            except asyncio.CancelledError:
                return
            except Exception:  # noqa: BLE001 - a broken cycle must not kill the worker
                log.exception("proxy health sweep failed")

    # --- views ---------------------------------------------------------------
    def public_pool(self) -> list[dict[str, Any]]:
        result = []
        for entry in self._config.proxies:
            item = entry.public()
            item["account_ids"] = self.accounts_on(entry.id)
            result.append(item)
        return result

    def public_bindings(self) -> dict[str, str]:
        return dict(self._config.bindings)

    def stats(self) -> dict[str, Any]:
        total = len(self._config.proxies)
        healthy = sum(1 for e in self._config.proxies if e.usable and
                      (not self._strict or e.exit_ip is not None))
        bound = len(self._config.bindings)
        return {
            "total": total,
            "healthy": healthy,
            "unhealthy": total - healthy,
            "bound_accounts": bound,
            "free": len(self._free_candidates()),
        }
