"""Client for the Ant Browser launch API.

Ant Browser (github.com/black-ant/Ant-Browser) is a Wails desktop app that exposes a
local HTTP API on ``127.0.0.1:19876`` (``launch_server`` in ``app.yaml``). It owns
browser profiles — each with its own ``userDataDir``, fingerprint argument list and
proxy — and starts one Chromium per launched profile. That is exactly the isolation
model muse2api needs, so the ``ant`` backend drives it instead of spawning Chromium
itself.

Two details matter:

* the API only listens on loopback, so muse2api must share the network namespace
  (same container / host networking);
* ``POST /api/launch`` returns ``cdpUrl`` pointing at the launch server's *unified*
  CDP entry, which always mirrors the most recently launched profile. With several
  accounts running at once that is the wrong browser, so we always use the returned
  ``debugPort`` to build a per-profile DevTools URL. Across network namespaces, a
  private forward for each debug port must preserve its port number.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "http://127.0.0.1:19876"
DEFAULT_HEADER = "X-Ant-Api-Key"


def _format_authority(host: str, port: int) -> str:
    if ":" in host:
        host = f"[{host}]"
    return f"{host}:{port}"


class AntClientError(RuntimeError):
    """The Ant Browser API is unreachable or answered with an error."""

    def __init__(self, message: str, *, status: int | None = None, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


_ANT_PROXY_SCHEMES = ("http", "https", "socks5")


def _ant_proxy_url(proxy_url: str) -> str:
    """The URL shape Ant's launcher accepts.

    Verified against 1.9.7: ``socks5h://`` is rejected with HTTP 500 (``不支持的代理协议``),
    while ``socks5://`` works. Chromium's SOCKS5 client resolves names through the proxy
    anyway, so downgrading keeps the anti-DNS-leak property.
    """
    text = proxy_url.strip()
    scheme, sep, rest = text.partition("://")
    if sep and scheme.lower() == "socks5h":
        return "socks5://" + rest
    return text


def _flat(payload: dict[str, Any]) -> dict[str, Any]:
    """Ant's profile payload, unwrapping a caller that already nested it."""
    inner = payload.get("profile")
    return dict(inner) if isinstance(inner, dict) else dict(payload)


# Ant 1.9.7 decodes the profile body with DisallowUnknownFields: any key outside this
# set answers 400 "invalid request body", including ``startUrls``/``tags``/``keywords``
# that its own GET response advertises.
_PROFILE_FIELDS = frozenset({
    "profileName", "userDataDir", "fingerprintArgs", "launchArgs",
    "proxyMode", "proxyConfig", "coreId",
})


def _for_ant(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep only fields the launch API accepts, dropping empty lists and unknown keys."""
    return {
        key: value
        for key, value in _flat(payload).items()
        if key in _PROFILE_FIELDS and value not in ([], "", None)
    }


class AntClient:
    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        api_key: str = "",
        header: str = DEFAULT_HEADER,
        timeout: float = 30.0,
        ready_timeout: float = 90.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        parsed = urlsplit(self.base_url)
        self.cdp_host = parsed.hostname or "127.0.0.1"
        self._api_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self.api_key = api_key
        self.header = header or DEFAULT_HEADER
        self.timeout = timeout
        self.ready_timeout = ready_timeout
        self._transport = transport

    # --- plumbing ------------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers[self.header] = self.api_key
        return headers

    async def _request(self, method: str, path: str, *, json: Any = None,
                       devtools: bool = False) -> Any:
        kwargs: dict[str, Any] = {}
        if self._transport is not None:
            kwargs["transport"] = self._transport
        url = path if path.startswith("http") else f"{self.base_url}{path}"
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout, trust_env=False, **kwargs,
            ) as client:
                headers = {"Accept": "application/json"} if devtools else self._headers()
                resp = await client.request(method, url, headers=headers, json=json)
        except httpx.HTTPError as exc:
            message = f"ant browser API unreachable at {self.base_url}: {type(exc).__name__}"
            raise AntClientError(message) from exc
        text = resp.text
        if resp.status_code >= 400:
            message = f"ant browser API {method} {path} -> HTTP {resp.status_code}"
            raise AntClientError(message, status=resp.status_code, body=text[:2000])
        if not text.strip():
            return {}
        try:
            return resp.json()
        except ValueError as exc:
            message = f"ant browser API {method} {path} answered non-JSON"
            raise AntClientError(message, status=resp.status_code, body=text[:500]) from exc

    # --- health --------------------------------------------------------------
    async def health(self) -> dict[str, Any]:
        data = await self._request("GET", "/api/health")
        return data if isinstance(data, dict) else {"ok": bool(data)}

    async def wait_ready(self, timeout: float | None = None) -> dict[str, Any]:
        """Poll ``/api/health`` until the app answers or the budget runs out."""
        budget = self.ready_timeout if timeout is None else timeout
        deadline = time.monotonic() + max(0.0, budget)
        last: Exception | None = None
        while True:
            try:
                return await self.health()
            except AntClientError as exc:
                last = exc
            if time.monotonic() >= deadline:
                message = f"ant browser API did not become ready in {budget:.0f}s"
                raise AntClientError(message) from last
            await asyncio.sleep(1.0)

    # --- profiles ------------------------------------------------------------
    async def list_profiles(self) -> list[dict[str, Any]]:
        data = await self._request("GET", "/api/profiles")
        if isinstance(data, dict):
            for key in ("profiles", "data", "items"):
                value = data.get(key)
                if isinstance(value, list):
                    return value
            return []
        return data if isinstance(data, list) else []

    async def find_profile(
        self, *, name: str | None = None, profile_id: str | None = None,
    ) -> dict[str, Any] | None:
        for profile in await self.list_profiles():
            if profile_id and profile.get("profileId") == profile_id:
                return profile
            if name and profile.get("profileName") == name:
                return profile
        return None

    async def create_profile(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Create a profile.

        The launch API takes the fields nested under ``profile``: a flat body answers
        HTTP 400 ``invalid request body``. The created profile comes back flat, with
        ``profileId`` at the top level.
        """
        data = await self._request(
            "POST", "/api/profiles", json={"profile": _for_ant(payload)},
        )
        return data if isinstance(data, dict) else {}

    async def update_profile(self, profile_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {"profile": _for_ant(payload)}
        try:
            data = await self._request("PATCH", f"/api/profiles/{profile_id}", json=body)
        except AntClientError as exc:
            if exc.status != 400:
                raise
            # Older builds accept the fields at the top level of the PATCH body.
            data = await self._request("PATCH", f"/api/profiles/{profile_id}",
                                       json=_for_ant(payload))
        return data if isinstance(data, dict) else {}

    async def ensure_profile(
        self,
        *,
        name: str,
        user_data_dir: str,
        fingerprint_args: list[str] | None = None,
        launch_args: list[str] | None = None,
        proxy_url: str | None = None,
        core_id: str = "",
        require_stopped: bool = False,
    ) -> dict[str, Any]:
        """Create the profile once, then keep its fingerprint/proxy in sync.

        Matched by ``profileName`` so a restart of muse2api adopts the existing
        profile (and its cookies) instead of creating a duplicate. ``proxyConfig`` is
        a URL string, not an object; ``__direct__`` is Ant's no-proxy sentinel.
        """
        payload: dict[str, Any] = {
            "profileName": name,
            "userDataDir": user_data_dir,
            "fingerprintArgs": list(fingerprint_args or []),
            "launchArgs": list(launch_args or []),
        }
        payload = _for_ant(payload)
        if proxy_url:
            payload["proxyMode"] = "local"
            payload["proxyConfig"] = _ant_proxy_url(proxy_url)
        elif require_stopped:
            payload["proxyMode"] = "fixed"
            payload["proxyConfig"] = "direct://"
        if core_id:
            payload["coreId"] = core_id
        existing = await self.find_profile(name=name)
        if existing:
            profile_id = str(existing.get("profileId") or "")
            if not profile_id:
                message = f"ant profile {name!r} has no profileId"
                raise AntClientError(message)
            if require_stopped:
                await self.require_stopped(profile_id)
            merged = await self.update_profile(profile_id, payload)
            return {**existing, **merged, "profileId": profile_id} if merged else existing
        created = await self.create_profile(payload)
        if not created.get("profileId"):
            found = await self.find_profile(name=name)
            if found:
                return found
            message = f"ant profile {name!r} was created without a profileId"
            raise AntClientError(message)
        return created

    async def delete_profile(self, profile_id: str) -> None:
        with contextlib.suppress(AntClientError):
            await self._request("DELETE", f"/api/profiles/{profile_id}")

    # --- runtime -------------------------------------------------------------
    async def profile_status(self, profile_id: str) -> dict[str, Any]:
        data = await self._request("GET", f"/api/profiles/{quote(profile_id, safe='')}/status")
        if (not isinstance(data, dict) or data.get("ok") is not True
                or not isinstance(data.get("running"), bool)):
            message = "ant did not return an authoritative profile runtime status"
            raise AntClientError(message)
        profile = data.get("profile")
        observed_id = profile.get("profileId") if isinstance(profile, dict) else None
        if data.get("profileId", observed_id) not in (None, profile_id):
            message = "ant runtime status does not match the requested profileId"
            raise AntClientError(message)
        return data

    async def require_stopped(self, profile_id: str) -> None:
        if (await self.profile_status(profile_id))["running"]:
            message = "ant profile is already running; stop it before changing its settings"
            raise AntClientError(message)

    async def verify_profile_port(self, profile_id: str, port: int) -> None:
        status = await self.profile_status(profile_id)
        if not status["running"] or self._profile_port(status.get("debugPort")) != port:
            message = "ant profile no longer owns its expected debugPort"
            raise AntClientError(message)

    async def launch(self, profile_id: str) -> dict[str, Any]:
        """Start the profile's browser and return ``{profileId, debugPort, pid, ...}``."""
        data = await self._request("POST", "/api/launch", json={"profileId": profile_id})
        if not isinstance(data, dict):
            message = "ant launch answered an unexpected body"
            raise AntClientError(message, body=str(data)[:500])
        if data.get("ok") is False:
            message = f"ant launch refused: {data.get('error') or 'unknown error'}"
            raise AntClientError(message, body=str(data)[:500])
        if data.get("profileId") != profile_id:
            message = "ant launch response does not match the requested profileId"
            raise AntClientError(message)
        port = self._profile_port(data.get("debugPort"))
        if str(data.get("cdpPort")) == str(port):
            message = "ant did not return a dedicated profile debugPort"
            raise AntClientError(message)
        return {**data, "debugPort": port}

    async def runtime_active(self) -> dict[str, Any]:
        data = await self._request("GET", "/api/runtime/active")
        return data if isinstance(data, dict) else {}

    async def runtime_stop(self, profile_id: str) -> dict[str, Any]:
        data = await self._request(
            "POST", "/api/runtime/stop", json={"profileId": profile_id, "matchMode": "unique"},
        )
        return data if isinstance(data, dict) else {}

    # --- DevTools ------------------------------------------------------------
    def _profile_port(self, debug_port: Any) -> int:
        try:
            port = int(str(debug_port))
        except ValueError as exc:
            message = "ant did not return a valid profile debugPort"
            raise AntClientError(message) from exc
        if not 1 <= port <= 65535 or port == self._api_port:
            message = "ant did not return a dedicated profile debugPort"
            raise AntClientError(message)
        return port

    def cdp_authority(self, debug_port: int) -> str:
        """``host:port`` where DevTools answers for this profile."""
        return _format_authority(self.cdp_host, self._profile_port(debug_port))

    def page_ws_url(self, debug_port: int, target_id: str) -> str:
        return f"ws://{self.cdp_authority(debug_port)}/devtools/page/{target_id}"

    def browser_ws_url(self, debug_port: int) -> str:
        """The browser-level endpoint (what CDPSession needs for ``Target.*``)."""
        return f"ws://{self.cdp_authority(debug_port)}/devtools/browser"

    def rewrite_cdp_url(self, url: str, debug_port: int) -> str:
        """Validate browser identity and retain the configured DevTools authority."""
        authority = self.cdp_authority(debug_port)
        try:
            parsed = urlsplit(url)
            path = parsed.path.split("/")
            valid = (
                parsed.scheme == "ws" and parsed.hostname and parsed.port == debug_port
                and parsed.username is None and not parsed.query and not parsed.fragment
                and path[:3] == ["", "devtools", "browser"] and len(path) == 4 and path[3]
            )
        except ValueError:
            valid = False
        if not valid:
            message = "DevTools returned an invalid browser URL for the profile debugPort"
            raise AntClientError(message)
        return urlunsplit(("ws", authority, parsed.path, "", ""))

    async def devtools_version(self, debug_port: int) -> dict[str, Any]:
        data = await self._request(
            "GET", f"http://{self.cdp_authority(debug_port)}/json/version", devtools=True,
        )
        return data if isinstance(data, dict) else {}

    async def targets(self, debug_port: int) -> list[dict[str, Any]]:
        data = await self._request(
            "GET", f"http://{self.cdp_authority(debug_port)}/json/list", devtools=True,
        )
        return data if isinstance(data, list) else []

    async def wait_devtools(self, debug_port: int, timeout: float | None = None) -> str:
        """Wait until the per-profile DevTools endpoint answers; return its ws URL."""
        debug_port = self._profile_port(debug_port)
        budget = self.ready_timeout if timeout is None else timeout
        deadline = time.monotonic() + max(0.0, budget)
        last: Exception | None = None
        while True:
            try:
                version = await self.devtools_version(debug_port)
            except AntClientError as exc:
                last = exc
            else:
                ws = version.get("webSocketDebuggerUrl")
                if ws:
                    return self.rewrite_cdp_url(str(ws), debug_port)
            if time.monotonic() >= deadline:
                message = f"DevTools on port {debug_port} did not answer in {budget:.0f}s"
                raise AntClientError(message) from last
            await asyncio.sleep(0.5)
