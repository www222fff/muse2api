# TODO

This file lists every reserved module and all outstanding work. It is the single source of truth for task assignment.

**How to claim a task**: open an issue titled `[Claim] <ID> <task name>` (for example `[Claim] B1 Direct HTTP protocol driver`), put your GitHub ID in the "Owner" column below, and submit a PR, so that nobody duplicates the work. See [CONTRIBUTING.md](CONTRIBUTING.md) for conventions and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the design.

Priorities: **P0** must be done first · **P1** core feature · **P2** better experience · **P3** nice to have

---

## Overview

| ID | Task | Priority | Location | Owner | Status |
|---|---|---|---|---|---|
| A1 | Install dependencies, get tests and lint passing | P0 | `tests/` | | Done (local; CI runs on push) |
| A2 | Test the browser driver with real accounts | P0 | `drivers/browser/` | | Not started |
| A3 | Verify how image/video generation is triggered | P0 | `drivers/browser/driver.py` | | Not started |
| A4 | Verify session renewal | P0 | `upstream/muse.py` | | Not started |
| A5 | Verify the Docker image builds and runs | P1 | `Dockerfile` | | Not started |
| A6 | Enable GitHub Actions CI | P1 | `.github/workflows/ci.yml` | | Done (workflow file in main) |
| B1 | Direct HTTP protocol driver | P1 | `drivers/http/` | | Not started |
| B2 | Reuse conversation threads to cut first-token latency | P2 | `drivers/browser/` | | Done |
| B3 | Quota lookup | P2 | `MuseDriver.quota` | | Partial (mock and browser driver done; http driver and quota-aware scheduling open) |
| C1 | `/v1/responses` endpoint | P1 | `api/routes/responses.py` | | Done (local; verified with the official OpenAI SDK streaming + non-streaming against the mock driver; real-account check pending) |
| C2 | `/v1/images/edits` endpoint | P1 | `api/routes/images.py` | | Done (SDK regression test in `tests/test_sdk_compat.py`; `mask` rejected, no inpainting) |
| C3 | Emulated tool calling | P2 | `core/prompt.py` | | Not started |
| C4 | Streaming heartbeats to avoid client timeouts | P2 | `api/routes/chat.py` | | Done |
| D1 | Support more cookie import formats | P1 | `api/routes/admin.py` | | Done |
| D2 | Cookie import browser extension | P2 | `web/extension/` | | Done |
| D3 | Web admin console | P2 | `web/` (new) | | Not started |
| D4 | SQLite / Redis storage backends | P3 | `accounts/store.py` | | Not started |
| E1 | Automatic media cleanup | P2 | `core/media.py` | | Done |
| E2 | Multiple API keys and rate limiting | P3 | `api/deps.py` | | Partial (per-key management done; rate limiting open) |
| E3 | Observability (metrics, logs) | P3 | `observability/` (new) | | Not started |
| F1 | Stateless-by-default chat: new thread + full history per request | P2 | `drivers/browser/driver.py` | | Done |
| F2 | Stateful tab reuse as explicit opt-in (non-empty `user` only) | P2 | `drivers/browser/driver.py` | | Done |
| F3 | Multi-user guidance: raise `account_max_concurrency`, isolate by API key | P3 | `api/deps.py`, docs | | Done |
| G1 | Per-account proxy pool: config, health checks, 1:1 binding | P1 | `accounts/proxies.py` | | Done |
| G2 | Force all upstream egress through the account's proxy (fail-closed) | P1 | `drivers/browser/driver.py`, `upstream/muse.py` | | Done |
| G3 | Ant Browser backend: one fingerprint profile per account | P1 | `drivers/browser/backends/`, `ant_client.py` | | Done (code; server acceptance pending) |
| G4 | Paste account import: `email----password[----2FA]` | P1 | `imports/`, `api/routes/admin_proxies.py` | | Done (`account_parser.py` + `proxy_parser.py`) |
| G5 | Interactive login tasks, session verification and screenshots | P1 | `services/login.py`, `api/routes/admin_login.py` | | Local tests pass; real-account acceptance pending |
| G6 | Dashboard: proxy pool, account drafts, environments and login tasks | P2 | `web/dashboard.html` | | Implemented |
| G7 | Real-account acceptance + switch port 5004 to the Ant backend | P1 | deployment | | Not started |

---

## A. Verification and live testing

All v0.1 code is written but has never been run. This group must be done first; otherwise later work has no reliable foundation.

### A1 Install dependencies, get tests and lint passing · P0
- Run `pip install -e '.[dev]'`, `pytest` and `ruff check .`, and fix every failure.
- All tests use the mock driver and make no network calls.
- **Done when**: `pytest` and `ruff check .` both pass locally.

### A2 Test the browser driver with real accounts · P0
- Import cookies from a real muse.ai account, set `MUSE2API_DRIVER=browser`, and verify each of the following:
  - the page reaches the "ready" state (`dom.PAGE_STATE`);
  - writing into the input box and clicking the send button work (`dom.fill_input`, `dom.CLICK_SEND`);
  - assistant replies are read correctly, with no duplicated or missing characters in the stream (`dom.CHAT_STATE`);
  - end-of-reply detection is accurate: it neither cuts replies short nor waits too long;
  - an expired cookie raises `UpstreamAuthError`, and running out of quota raises `UpstreamQuotaError`.
- The DOM selectors have not been checked against the real page yet and may be wrong or outdated; update `drivers/browser/dom.py` to match the actual page.
- Verify that multi-account isolation via `Target.createBrowserContext` works.
- **Done when**: two or more accounts reliably complete streaming and non-streaming chats, and the findings are written up under `docs/`.

### A3 Verify how image/video generation is triggered · P0
- Generation is currently triggered by prefixing the prompt with "Generate an image / a video" (`BrowserDriver._media_prompt`). Confirm that muse.ai reliably generates media when asked this way.
- If the web app has a dedicated image/video entry point (a button, a mode switch, ...), use that instead.
- Confirm that aspect ratio (`16:9`, ...) and video duration are actually honoured.
- Confirm the attachment selector for results (`dom.ATTACHMENT`) and the download logic (`dom.fetch_as_base64`).
- **Done when**: text-to-image and text-to-video with a first frame both reliably produce files.

### A4 Verify session renewal · P0
- Verify that calling `/api/session` really returns fresh cookies and extends the lifetime of `hatch_vml`.
- Verify the parameters and effect of `/api/hatch/vm/wake`.
- Determine a sensible renewal interval and update the default of `MUSE2API_KEEPALIVE_INTERVAL`.
- **Done when**: with keepalive enabled, an account stays usable for three days or more.

### A5 Verify the Docker image builds and runs · P1
- `docker compose up -d --build` succeeds, and the browser driver can start Chromium inside the container.
- Check whether Chromium's sandbox flags need adjusting when the container runs as a non-root user.

### A6 Enable GitHub Actions CI · P1
- The repository already contains `.github/workflows/ci.yml` (lint and tests on Python 3.10 / 3.12).
- Pushing this file with a token requires the `workflow` scope; pushing over SSH does not.
- **Done when**: PRs run CI automatically and show the result.

---

## B. Drivers

### B1 Direct HTTP protocol driver · P1
Talk to muse.ai's backend directly, without a browser. This removes Chromium and significantly reduces latency and memory usage.
1. Capture and analyse the web app's traffic when sending a message (endpoints, handshake, framing, auth headers) and document it in `docs/protocol.md`.
2. Implement a transport client under `drivers/http/` that opens a session using the account's cookies.
3. Implement `chat_stream` by converting upstream incremental events into text deltas.
4. Implement image and video generation and attachment download.
5. Use recorded real responses as test fixtures; CI must not contact the real service.
- A more detailed step-by-step breakdown is in the docstring at the top of `drivers/http/driver.py`.
- **Done when**: chat works with `MUSE2API_DRIVER=http` and passes the same API tests as the browser driver.

### B2 Reuse conversation threads to cut first-token latency · P2
Done. A follow-up whose `messages` continue the conversation already on the page stays on that tab and only the new user text is sent. Pass `user` to keep one person on one account (`affinity`, the default). A different history, a different `user`, a stuck page, or a long thread opens a fresh page.

### B3 Quota lookup · P2
- Implement `MuseDriver.quota` to read the account's plan, weekly usage and remaining quota.
- Show quota in `/admin/accounts`, and let scheduling prefer accounts with plenty of quota left.
- Also declare `quota=True` in `DriverCapabilities` and add a fake implementation to `MockDriver`.
- **Partially done (2026-10-04)**: `MockDriver` declares `quota=True` and returns a deterministic fake snapshot; `GET /admin/accounts/{id}/quota` persists the snapshot into account meta (visible in `GET /admin/accounts`). Real browser/http driver quota lookup still open.
- **Browser driver done (2026-10-24)**: `BrowserDriver.quota` reads Settings → Usage on an idle tab (en / zh-CN / zh-TW labels), cached 30 min (`MUSE2API_QUOTA_CACHE_S`); `?refresh=1` bypasses the cache; the dashboard shows it per account. http driver and quota-aware scheduling still open.

---

## C. Protocol

### C1 `/v1/responses` endpoint · P1
- Support the OpenAI Responses API (used by default by newer clients such as Codex).
- Convert `input` and `instructions` and pass them to `flatten_messages`, reusing `Gateway.chat_stream`.
- Streaming must emit Responses API events (`response.created`, `response.output_text.delta`, `response.completed`, ...).
- **Done when**: the official OpenAI SDK's `client.responses.create()` works both streaming and non-streaming.

### C2 `/v1/images/edits` endpoint · P1
- Parse the multipart form (`image` / `image[]`, `prompt`, `size`, `response_format`).
- Put the uploaded images into `ImageRequest.reference_images` and reuse the response shaping from `generate_images`.
- **Done when**: the official SDK's `client.images.edit()` works.
- **Done (2026-10-25)**: `POST /v1/images/edits` takes multipart `image`/`image[]` + `prompt` and reuses the generations shaping; the official SDK's `client.images.edit()` is covered by `test_sdk_images_edit` in `tests/test_sdk_compat.py`. `mask` is rejected because muse.ai cannot inpaint a region.

### C3 Emulated tool calling · P2
- muse.ai has no native function calling. The idea is to describe the available tools and an output format in the prompt, parse tool calls out of the reply, and convert them to OpenAI's `tool_calls` format.
- muse.ai may refuse to follow the requested format, so verify feasibility first and ship it behind a config flag that is off by default.

### C4 Streaming heartbeats to avoid client timeouts · P2
- Streaming requests wait for the first chunk before responding, which can take up to 45 seconds (`first_token_timeout`). Some clients and reverse proxies time out in the meantime.
- Approach: optionally return 200 immediately and send SSE comment lines (`: keepalive`) as heartbeats while waiting. The trade-off is that errors can then no longer be reported as HTTP status codes.

---

## D. Accounts and administration

### D1 Support more cookie import formats · P1
- `/admin/accounts` currently only accepts `{"cookies": {"name": "value"}}`.
- Add support for a raw `Cookie: a=1; b=2` request header string and for JSON arrays exported by extensions such as EditThisCookie (which include expiry times).
- Support importing multiple accounts in one request.

### D2 Cookie import browser extension · P2
- Create an `extension/` directory with a Chrome / Edge extension.
- With one click in a browser that is logged in to muse.ai, it reads all cookies (including HttpOnly cookies that page scripts cannot see, with their expiry times) and pushes them to `/admin/accounts`.
- Requires handling CORS on the server side.
- **Done (2026-10-24)**: MV3 popup in `src/muse2api/web/extension/`, served zipped at `GET /admin/extension.zip` and from the dashboard. It posts with the admin key from the extension context, so no CORS change was needed.

### D3 Web admin console · P2
- Create a `web/` directory, built on the existing `/admin/*` endpoints.
- Features: service status, account list (state / cooldown / errors / quota), importing and editing accounts, task list, media library, and an interactive API tester.
- Any tech stack is fine. Prefer a build output that FastAPI can serve as static files, so deployment gains no extra steps.

### D4 SQLite / Redis storage backends · P3
- Implement the `AccountStore` protocol in `accounts/store.py`, selectable through configuration.
- A Redis backend prepares for multi-instance deployments (the per-account concurrency counters would then also need to be shared across processes).

---

## E. Operations

### E1 Automatic media cleanup · P2
- Generated images and videos stay in `data/media/` forever; there is no cleanup.
- Add retention-time or size-limit settings and clean up periodically in the background.

### E2 Multiple API keys and rate limiting · P3
- There is currently a single API key and a single admin key.
- Support multiple keys (each with its own rate limit and usage statistics), managed through the admin API.
- **Partially done**: per-key management is done (`POST/GET/PATCH/DELETE /admin/keys`, plus `/admin/keys/usage`). Per-key rate limiting still open.

**Out-of-board note (2026-10-19)**: an SSRF guard for server-side image fetches (`core/media.py`, commit `a7759d4`) was implemented outside this numbering. It is *not* this E2 task, so the numbering is unchanged; this note exists to avoid confusion.

### E3 Observability · P3
- Expose Prometheus metrics: request count, latency, first-token latency, per-account success/failure counts, queue wait time.
- Structured request logs with a unique ID per request for troubleshooting.

---

## F. Conversation state

Background: the browser driver reuses tabs keyed by the OpenAI `user` field
(`conversation_hint`). Standard frontends usually do not send `user`, so
anonymous requests used to latch onto each other's threads.

### F1 Stateless-by-default chat · P2
- Every request opens a new thread and sends the full flattened history, so
  behaviour matches OpenAI's stateless contract and can never cross-talk.
- Cost: multi-turn requests resend history (roughly (N+1)/2x tokens for N
  rounds) plus per-request thread-creation latency.

### F2 Stateful tab reuse as explicit opt-in · P2
- Only reuse a tab's thread when the client passes a non-empty `user`, and
  document `user` as the conversation key. Anonymous requests always take
  the F1 path.

### F3 Multi-user guidance · P3
- Document raising `account_max_concurrency` so parallel conversations get
  separate tabs instead of wiping each other on one tab, and consider
  isolating tabs by API key as well as by `user`.

**Done (2026-10-29)**:
- F1: anonymous requests never continue a thread. `_begin_chat` prefers a
  stateless tab, never restores the saved thread into it, and the follow-up
  delta is only computed for a non-empty hint. After the reply the tab is
  forgotten and nothing is written to `account.meta["hot_page"]`.
- F2: only a non-empty `user` keeps the thread for the next turn.
- F3: the conversation key is `<key_id>:<user>` (`api/deps.py`
  `conversation_key`), so two API keys sending the same `user` never share a
  thread. README "Multi-turn conversations" documents `user` and raising
  `MUSE2API_ACCOUNT_MAX_CONCURRENCY`.
- Regression tests in `tests/test_browser_tabs.py` and `tests/test_api.py`.

---

## G. Environments, proxies and account login (2026-12)

Goal: every account is one identity — one proxy exit IP, one browser fingerprint, its own
Ant Browser profile — and can be signed in from the dashboard.

### G1 Per-account proxy pool · P1
- `accounts/proxies.py`: `ProxyStore` (atomic `data/proxies.json`, 0600) and `ProxyPool`
  (health checks, exit-IP probe, exclusive binding).
- A proxy carries `max_accounts` (default 1); `resolve()` raises `ProxyUnavailable` instead
  of ever falling back to a direct connection.
- **Done when**: `pytest tests/test_proxy_pool.py` passes and `/admin/proxies` round-trips.

### G2 Forced proxy egress · P1
- `MuseDriver.egress_proxy()` returns the bound proxy URL, or `None` only when the pool is
  disabled or the account is explicitly allowed direct egress.
- `renew_session` and the browser launch both take that proxy; a bound account with an
  unhealthy proxy fails closed (`proxy_unavailable`).
- **Done when**: an unhealthy binding returns 503 and never a direct request.

### G3 Ant Browser backend · P1
- `create_backend(settings)` picks `local` (shared Chromium, per-account context),
  `local-fp` (one fingerprint-chromium per account) or `ant` (Ant Browser launch API,
  consumes the same fingerprint args).
- Each account gets `ant_profile_id` and a stable `fingerprint_seed`.
- Install and Xvfb recipe: [docs/DEPLOY-ANT.md](docs/DEPLOY-ANT.md).

### G4 Paste account import · P1
- `POST /admin/import/preview` and `/admin/import/commit` with `kind="account"`.
- Formats: `email----password`, plus an optional `----<TOTP secret | 6-digit code>`;
  a live code is used once and never stored (`totp_is_code`).
- Commit upserts the account (email kept in `meta.email`), stores credentials and can
  auto-bind free proxies when counts match.
- **Done when**: `tests/test_admin_account_import.py` passes and the real parser covers the
  formats users actually paste.

### G5 Login tasks · P1
- `POST /admin/accounts/drafts` creates a pending account. Bind a checked proxy and
  start interactive authorization with `POST /admin/accounts/{id}/login`.
- The account holder completes authorization in Ant. The gateway verifies the resulting
  session via the bound proxy. The screenshot is available while the task awaits input.
- Requires `MUSE2API_BROWSER_BACKEND=ant` (answers `login_requires_ant` otherwise).

### G6 Dashboard · P2
- Proxy pool section (add / edit / delete / bulk check / bind), account rows with proxy,
  exit IP and login state, and a login-task panel that polls every 3 seconds with a
  screenshot modal.

### G7 Acceptance · P1
- Two authorized accounts, two dedicated proxies: log in both from the dashboard, confirm
  distinct exit IPs and fingerprints, confirm a chat on each, then move port 5004 to
  `MUSE2API_BROWSER_BACKEND=ant`.
- Rollback: keep the previous image tag and `data/accounts.json.bak`.

### Known gaps
- Ant profile deletion leaves `data/<profileId>/` behind (verified in the P0 spike).
- Real Ant Browser acceptance still needs two controlled profiles and dedicated proxies.
