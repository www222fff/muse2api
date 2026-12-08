# Architecture

## Layers

```mermaid
flowchart TB
    subgraph api["api/ — OpenAI protocol layer"]
        direction LR
        api_routes["routes/<br/>chat · images · videos · media<br/>models · responses · health · admin · dashboard"]
        api_support["schemas.py · deps.py · middleware.py"]
    end

    subgraph services["services/ — service layer"]
        direction LR
        svc_gateway["gateway.py<br/>pooled accounts + failover"]
        svc_tasks["tasks.py<br/>background long-running tasks"]
        svc_container["container.py<br/>dependency wiring"]
        svc_reqlog["request_log.py<br/>request log (SQLite)"]
    end

    subgraph accounts["accounts/ — account pool"]
        direction TB
        acc_pool["model.py · store.py · pool.py"]
        acc_keepalive["keepalive.py<br/>session renewal"]
    end

    subgraph auth["auth/"]
        auth_keys["keys.py<br/>per-client API keys"]
    end

    subgraph core["core/ — upstream-agnostic"]
        direction TB
        core_models["models.py<br/>registry · aliases"]
        core_prompt["prompt.py<br/>messages → prompt"]
        core_media["media.py · matting.py<br/>storage · inputs"]
    end

    subgraph drivers["drivers/ — the only layer that talks to muse.ai"]
        direction LR
        drv_base["base.py<br/>MuseDriver interface"]
        drv_mock["mock.py<br/>offline driver"]
        drv_browser["browser/<br/>Chromium + CDP"]
        drv_http["http/<br/>direct protocol (reserved)"]
        drv_registry["registry.py"]
    end

    upstream["upstream/muse.py<br/>upstream constants · session renewal"]

    api --> services
    services --> accounts & auth & core
    accounts & auth & core --> drivers
    drivers --> upstream
```

Dependencies flow strictly downward: `api → services → accounts/auth/core → drivers → upstream`. Routes never call a driver directly, and drivers know nothing about the HTTP wire format.

## Lifecycle of a chat request

1. `routes/chat.py` validates the request, `resolve_model` resolves aliases, and `flatten_messages` merges the conversation into a single prompt and extracts images.
2. `Gateway.chat_stream` leases an account through `AccountPool.lease()` (chosen by the configured strategy and subject to the per-account concurrency limit).
3. It calls `driver.chat_stream(account, ChatRequest)` and receives text deltas.
4. On failure:
   - `UpstreamAuthError`: the account is marked `invalid`;
   - `UpstreamQuotaError`: the account cools down for at least one hour;
   - any other retryable error: the account cools down for `account_cooldown` seconds;
   - if nothing has been sent to the client yet, the request is retried on another account (up to `max_failover` times).
5. For streaming, the route pulls the first delta before returning 200, so errors such as "no account available" or "upstream authentication failed" come back with the right HTTP status code.

## Driver contract

```python
class MuseDriver(ABC):
    name: str
    requires_account: bool
    capabilities: DriverCapabilities

    async def startup(self) / shutdown(self)
    async def health(self) -> dict
    def chat_stream(self, account, ChatRequest) -> AsyncIterator[str]   # required
    async def generate_image(self, account, ImageRequest) -> list[MediaResult]
    async def generate_video(self, account, VideoRequest) -> MediaResult
    async def renew_session(self, account) -> SessionInfo
    async def quota(self, account) -> dict
```

- Unimplemented capabilities raise `FeatureNotImplemented` (HTTP 501) so the upper layers can degrade gracefully.
- Errors must be mapped to the `Upstream*` types in `errors.py`; the account pool relies on them to decide an account's state.
- Drivers are not responsible for retries, persistence or building URLs.

## Browser driver notes

- One Chromium process. Each account gets its own isolated browser context via `Target.createBrowserContext` (up to `MUSE2API_ACCOUNT_MAX_CONCURRENCY` tabs, one window per tab — Chromium throttles background tabs of a shared window), so switching accounts never requires clearing cookies.
- Chat is stateless unless the client sends `user`: an anonymous request always opens `/thread/new` with the full history and keeps nothing afterwards. With `user` (scoped by API key as `<key_id>:<user>`), a follow-up whose history continues the stored turns stays on that conversation and only the new user text is sent. The thread URL is stored on the account, so a later request reopens that muse chat instead of `/thread/new`. A different history or a different `user` opens a fresh page. The default pool strategy is `affinity`.
- All DOM selectors and in-page scripts live in `drivers/browser/dom.py`. When muse.ai changes its UI, this is usually the only file that needs updating.
- Text is written into the textarea through the native value setter plus an `input` event, so React picks it up and long prompts stay fast. If the send button cannot be found, it falls back to pressing Enter.
- Output detection polls the text of the last assistant bubble and emits the new part. The reply is considered finished once the Stop button is gone and the text has stopped changing.
- Media: wait for a new attachment node, then `fetch()` its `blob:` URL inside the page and return the bytes as base64.

## Per-account environments

Every account is one device: `drivers/browser/environments.py` derives a frozen
`LaunchSpec` from `Account.fingerprint_seed` — user-data directory, `--fingerprint`
seed, platform/UA/locale/timezone, and the account's proxy. The spec is a pure
function of `(account.id, seed, settings, proxy)`; the seed is frozen on first use so
a restarted browser never drifts, and two accounts cannot share a directory or an
otherwise identical environment.

The driver reaches a browser through a pluggable backend (`drivers/browser/backends/`),
selected by `MUSE2API_BROWSER_BACKEND`:

| backend | isolation | notes |
| --- | --- | --- |
| `local` | one shared Chromium, one browser context per account | legacy; refuses accounts that have a bound proxy, because they would egress from the host |
| `local-fp` | one fingerprint-chromium process per account | own port, own profile dir, own `--proxy-server`; no external dependency |
| `ant` | one Ant Browser profile (and Chromium) per account | drives the Ant Launch API; see [DEPLOY-ANT.md](DEPLOY-ANT.md) |

`BrowserDriver` keeps one `Engine` (port + CDP session + optional context) per account
and reuses it across tabs; `Release`/`discard_session` tears it down for per-account
backends and only disposes the context for the shared one.

## Proxy pool (1 account → 1 proxy)

`accounts/proxies.py` is an exclusive pool: an account is bound to at most one proxy
and a proxy to at most one account. `resolve()` **raises** `ProxyUnavailable` instead of
returning `None`, so a request for a bound account can never silently egress from the
host; `MUSE2API_ALLOW_DIRECT_EGRESS=true` is the explicit override. The same rule
applies to the browser (`--proxy-server`) and to non-browser calls
(`renew_session` uses `httpx(... proxy=..., trust_env=False)`).

Health checks run on an interval, and `exit_ip` is recorded per proxy: an account whose
proxy changes exit IP between checks is flagged, because "one account, one IP" is the
whole point of the binding.

## Login tasks

`services/login.py` runs an account login as a state machine driven over CDP:
`provisioning → launching → opening → submitting → [totp] → capturing → verifying`.
It uses that account's own Ant profile, so the profile keeps the cookies; the captured
jar is verified through the account's proxy (`renew_session`) and only then written to
the pool. `mode=manual` opens the page and waits for an operator, exposing the latest
screenshot through `/admin/logins/{id}/screenshot`.

## Roadmap

Reserved modules and outstanding work are tracked in [TODO.md](../TODO.md) at the repository root.
