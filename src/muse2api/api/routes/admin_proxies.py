"""Admin endpoints for the proxy pool and the paste importer.

The pool exists so that no two muse.ai accounts share an exit IP (see
``accounts/proxies.py``); these routes are its operator surface: CRUD, account
bindings, health checks and the two-step paste import (preview -> commit).

Nothing here returns a proxy password. Entries are rendered through
``ProxyEntry.public()`` (password ``"***"``), previews only expose ``has_auth``, and
commits re-parse the pasted text instead of accepting credentials back from the
client. Errors carried in the commit report name a line and a reason, never a URL
with credentials.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends

from ...accounts.credentials import Credentials
from ...accounts.model import Account, AccountStatus
from ...accounts.proxies import ProxyEntry
from ...errors import (
    FeatureNotImplemented,
    InvalidRequest,
    Muse2APIError,
    ProxyConflict,
)
from ...imports.types import (
    ImportIssue,
    ProxyDraft,
    build_proxy_url,
    redact_line,
    split_proxy_url,
)
from ...services.container import Services
from ..deps import get_services, require_admin_key
from ..schemas import (
    MASKED_PASSWORD,
    ImportCommit,
    ImportPreview,
    ProxyBindRequest,
    ProxyCheckRequest,
    ProxyCreate,
    ProxyImportCommit,
    ProxyUpdate,
)

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin_key)])

MAX_IMPORT_BYTES = 1024 * 1024
"""Pasted text above 1 MiB is refused before parsing; the item count is additionally
capped by ``settings.import_max_lines``."""


# ---------------------------------------------------------------- helpers
def _parser() -> Any:
    """The shared paste parser, or ``None`` while ``imports/proxy_parser`` is missing.

    Resolved lazily on purpose: the parser is built by a separate work stream, and the
    admin API must keep working (answering 501 for the import routes) until it lands.
    """
    try:
        from ...imports.proxy_parser import parse_proxy_document
    except ImportError:
        return None
    return parse_proxy_document


def _draft_from_url(url: str, *, default_protocol: str = "http") -> ProxyDraft:
    """Parse an operator-supplied URL; a bare ``host:port`` takes ``default_protocol``.

    Raises ``InvalidRequest`` (400) for anything unusable. The message never repeats
    the URL, which may contain a password.
    """
    text = (url or "").strip()
    if not text:
        raise InvalidRequest("url must not be empty")
    if "://" not in text:
        text = f"{default_protocol}://{text}"
    try:
        return split_proxy_url(text)
    except ValueError as exc:
        raise InvalidRequest(f"invalid proxy url: {exc}"[:200]) from None


def _dedupe_key(entry: ProxyEntry) -> str:
    """Same endpoint + same user is the same proxy; the password is not part of the key."""
    return f"{entry.protocol}://{entry.host}:{entry.port}#{entry.username}"


def _conflicting(svc: Services, key: str, *, ignore_id: str | None = None) -> ProxyEntry | None:
    for entry in svc.proxies.all():
        if entry.id != ignore_id and _dedupe_key(entry) == key:
            return entry
    return None


# ---------------------------------------------------------------- CRUD
@router.get("/proxies")
async def list_proxies(svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    """Every proxy with the accounts bound to it (``password`` is always masked)."""
    return {"data": svc.proxies.public_pool(), "stats": svc.proxies.stats()}


@router.post("/proxies", status_code=201)
async def create_proxy(body: ProxyCreate,
                       svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    draft = _draft_from_url(body.url)
    entry = ProxyEntry(
        name=body.name.strip() or draft.default_name(),
        protocol=draft.protocol,
        host=draft.host,
        port=draft.port,
        username=draft.username,
        password=draft.password,
        priority=body.priority,
        tags=[tag for tag in body.tags if tag],
        max_accounts=body.max_accounts,
        health_check_url=body.health_check_url.strip(),
        enabled=body.enabled,
        source="manual",
    )
    if _conflicting(svc, _dedupe_key(entry)) is not None:
        raise ProxyConflict(f"proxy already exists: {entry.display_url}")
    created = await svc.proxies.add(entry)
    return {"data": created.public()}


@router.patch("/proxies/{proxy_id}")
async def update_proxy(proxy_id: str, body: ProxyUpdate,
                       svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    entry = svc.proxies.get(proxy_id)
    changes: dict[str, Any] = {}
    if body.url is not None:
        draft = _draft_from_url(body.url)
        changes.update(protocol=draft.protocol, host=draft.host, port=draft.port,
                       username=draft.username, password=draft.password)
    if body.name is not None:
        changes["name"] = body.name.strip()
    if body.username is not None:
        changes["username"] = body.username
    if body.password is not None and body.password != MASKED_PASSWORD:
        changes["password"] = body.password
    if body.priority is not None:
        changes["priority"] = body.priority
    if body.tags is not None:
        changes["tags"] = [tag for tag in body.tags if tag]
    if body.health_check_url is not None:
        changes["health_check_url"] = body.health_check_url.strip()
    if body.enabled is not None:
        changes["enabled"] = body.enabled
    if body.max_accounts is not None:
        bound = len(svc.proxies.accounts_on(proxy_id))
        if body.max_accounts < bound:
            raise ProxyConflict(
                f"proxy serves {bound} account(s); max_accounts cannot drop to {body.max_accounts}")
        changes["max_accounts"] = body.max_accounts
    if not changes:
        return {"data": entry.public()}
    candidate = entry.model_copy(update=changes)
    if _conflicting(svc, _dedupe_key(candidate), ignore_id=proxy_id) is not None:
        raise ProxyConflict(f"another proxy already uses {candidate.display_url}")
    updated = await svc.proxies.update(proxy_id, **changes)
    return {"data": updated.public()}


@router.delete("/proxies/{proxy_id}")
async def delete_proxy(proxy_id: str, svc: Annotated[Services, Depends(get_services)],
                       *, force: bool = False) -> dict[str, Any]:
    """Delete a proxy. ``force=true`` unbinds its accounts instead of answering 409."""
    unbound = await svc.proxies.remove(proxy_id, force=force)
    if unbound:
        cleared = False
        for account_id in unbound:
            account = svc.pool.get(account_id)
            if account is not None and account.proxy_id == proxy_id:
                account.proxy_id = None
                account.session_proxy_route = None
                account.exit_ip = None
                cleared = True
        if cleared:
            await svc.pool.persist()
    return {"ok": True, "unbound": unbound}


@router.post("/proxies/check")
async def check_proxies(body: ProxyCheckRequest,
                        svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    """Probe the pool (or the listed proxies) and persist the health outcome."""
    result = await svc.proxies.check(body.ids, probe_ip=body.probe_ip)
    return {
        "ok": True,
        "checked": result["checked"],
        "healthy": result["healthy"],
        "stats": svc.proxies.stats(),
    }


# ---------------------------------------------------------------- account bindings
@router.post("/accounts/{account_id}/proxy")
async def bind_account_proxy(account_id: str, body: ProxyBindRequest,
                             svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    """Bind, rebind or (``proxy_id=null``) unbind the account's exclusive proxy."""
    async with svc.pool.maintain(account_id, idle=False) as account:
        previous = svc.proxies.bound_proxy_id(account_id)
        if body.proxy_id:
            entry = await svc.proxies.bind(account_id, body.proxy_id)
            account.proxy_id = entry.id
        else:
            await svc.proxies.unbind(account_id)
            account.proxy_id = None
        if previous != account.proxy_id:
            account.session_proxy_route = None
            account.exit_ip = None
        await svc.pool.persist()
    return {"data": account.public()}


# ---------------------------------------------------------------- paste import
def _parse(svc: Services, body: ImportPreview) -> Any:
    if body.kind == "account":
        return _parse_accounts(svc, body)
    text = body.text
    if not text.strip():
        raise InvalidRequest("text must not be empty")
    size = len(text.encode("utf-8"))
    if size > MAX_IMPORT_BYTES:
        raise InvalidRequest(
            f"text is {size} bytes; this endpoint accepts at most {MAX_IMPORT_BYTES} bytes "
            "(1 MiB). Split the list and import it in parts.")
    parser = _parser()
    if parser is None:
        raise FeatureNotImplemented(
            "the paste importer (muse2api.imports.proxy_parser) is not available in this build")
    return parser(
        text,
        default_protocol=body.default_protocol,
        name_prefix=body.name_prefix,
        max_items=max(1, svc.settings.import_max_lines),
    )


def _preview_item(index: int, draft: ProxyDraft) -> dict[str, Any]:
    """One parsed line without its password: only the credential *shape* is disclosed."""
    return {
        "index": index,
        "url": build_proxy_url(draft.protocol, draft.host, draft.port),
        "name": draft.name or draft.default_name(),
        "protocol": draft.protocol,
        "host": draft.host,
        "port": draft.port,
        "username": draft.username,
        "has_auth": bool(draft.username or draft.password),
        "tags": list(draft.tags),
        "line": draft.line,
    }


def _preview_issue(issue: ImportIssue) -> dict[str, Any]:
    return {"line": issue.line, "raw": redact_line(str(issue.raw)), "reason": str(issue.reason)}


@router.post("/import/preview")
async def import_preview(body: ImportPreview,
                         svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    """Parse pasted text and describe what a commit would add; nothing is persisted."""
    result = _parse(svc, body)
    if body.kind == "account":
        items, issues = result.items, result.issues
        return {
            "kind": "account",
            "format": result.format,
            "items": [_preview_account_item(i, draft) for i, draft in enumerate(items)],
            "issues": [_preview_issue(issue) for issue in issues],
        }
    return {
        "kind": "proxy",
        "format": result.format,
        "items": [_preview_item(i, draft) for i, draft in enumerate(result.items)],
        "issues": [_preview_issue(issue) for issue in result.issues],
    }


async def _auto_bind(svc: Services, imported: list[ProxyEntry]) -> int:
    """Pair unbound accounts with free proxies 1:1 when the two counts match exactly.

    Accounts go in creation order; proxies go in import order first, then in pool
    order. A mismatch means the operator decides, so nothing is bound.
    """
    unbound = sorted(
        (acc for acc in svc.pool.all()
         if not acc.proxy_id and svc.proxies.bound_proxy_id(acc.id) is None),
        key=lambda acc: (acc.created_at, acc.id),
    )
    pairs = await svc.proxies.assign_pending([acc.id for acc in unbound],
                                             [entry.id for entry in imported])
    if pairs:
        for account in unbound:
            if account.id in pairs:
                account.proxy_id = pairs[account.id]
        await svc.pool.persist()
    return len(pairs)


def _check_text(text: str, svc: Services) -> str:
    """Validate pasted text before it reaches a parser."""
    if not text.strip():
        raise InvalidRequest("text must not be empty")
    size = len(text.encode("utf-8"))
    if size > MAX_IMPORT_BYTES:
        raise InvalidRequest(
            f"text is {size} bytes; this endpoint accepts at most {MAX_IMPORT_BYTES} bytes "
            "(1 MiB). Split the list and import it in parts.")
    _ = svc
    return text


def _account_parser() -> Any:
    """The account paste parser, or ``None`` while ``imports/account_parser`` is missing."""
    try:
        from ...imports.account_parser import parse_account_document
    except ImportError:
        return None
    return parse_account_document


def _parse_accounts(svc: Services, body: ImportPreview) -> Any:
    text = _check_text(body.text, svc)
    parser = _account_parser()
    if parser is None:
        raise FeatureNotImplemented(
            "the account paste importer (muse2api.imports.account_parser) is not available "
            "in this build")
    return parser(text, max_items=max(1, svc.settings.import_max_lines))


def _preview_account_item(index: int, draft: Any) -> dict[str, Any]:
    """One parsed account without its password or TOTP secret."""
    return {
        "index": index,
        "email": draft.email,
        "label": draft.label or draft.email,
        "has_password": bool(draft.password),
        "has_totp": bool(draft.totp_secret),
        "totp_is_code": bool(draft.totp_is_code),
        "totp_issuer": draft.totp_issuer,
        "has_cookies": bool(draft.cookies),
        "line": draft.line,
    }


async def _commit_accounts(svc: Services, body: ImportCommit) -> dict[str, Any]:
    """Persist parsed accounts plus their credentials; never returns secrets."""
    result = _parse_accounts(svc, body)
    include = set(body.include) if body.include is not None else None
    known = {
        str(acc.meta.get("email") or "").strip().lower(): acc
        for acc in svc.pool.all()
        if acc.meta.get("email")
    }
    created = skipped = updated = creds_saved = 0
    errors: list[dict[str, Any]] = []
    for index, draft in enumerate(result.items):
        if include is not None and index not in include:
            skipped += 1
            continue
        email = str(draft.email or "").strip().lower()
        if not email:
            errors.append({"index": index, "line": draft.line,
                           "reason": "account has no email"})
            continue
        existing = known.get(email)
        if existing is not None and body.on_conflict == "skip":
            skipped += 1
            continue
        if existing is None:
            account = Account(
                label=draft.label or draft.email,
                status=AccountStatus.PENDING,
                enabled=True,
                cookies=dict(draft.cookies or {}),
            )
            account.meta["email"] = email
            account.meta["source"] = "import"
            created += 1
        else:
            account = existing
            account.meta["email"] = email
            if draft.cookies:
                account.cookies.update(draft.cookies)
            updated += 1
        try:
            saved = await svc.pool.upsert(account)
        except Muse2APIError as exc:
            errors.append({"index": index, "line": draft.line, "reason": exc.message})
            continue
        known[email] = saved
        if draft.password or draft.totp_secret or draft.totp_is_code:
            await svc.credentials.upsert(Credentials(
                account_id=saved.id,
                email=draft.email,
                password=draft.password,
                # A pasted 6-digit code is a one-off, never a stored secret.
                totp_secret="" if draft.totp_is_code else draft.totp_secret,
                totp_issuer=draft.totp_issuer,
                label=draft.label,
                source="import",
            ))
            creds_saved += 1
    bound = await _auto_bind(svc, []) if body.auto_bind else 0
    return {
        "kind": "account",
        "format": result.format,
        "created": created,
        "skipped": skipped,
        "updated": updated,
        "credentials": creds_saved,
        "bound": bound,
        "errors": errors,
    }


async def _commit(svc: Services, body: ImportCommit) -> dict[str, Any]:
    if body.kind == "account":
        return await _commit_accounts(svc, body)
    result = _parse(svc, body)
    include = set(body.include) if body.include is not None else None
    pool = svc.proxies
    known = {_dedupe_key(entry): entry for entry in pool.all()}
    created = skipped = updated = 0
    touched: list[ProxyEntry] = []
    errors: list[dict[str, Any]] = []
    for index, draft in enumerate(result.items):
        if include is not None and index not in include:
            skipped += 1
            continue
        existing = known.get(draft.dedupe_key)
        if existing is not None:
            if body.on_conflict == "update":
                await pool.update(
                    existing.id,
                    name=draft.name or existing.name,
                    priority=draft.priority if body.priority is None else body.priority,
                )
                updated += 1
                touched.append(existing)
            else:
                skipped += 1
            continue
        entry = ProxyEntry(
            name=draft.name or draft.default_name(),
            protocol=draft.protocol,
            host=draft.host,
            port=draft.port,
            username=draft.username,
            password=draft.password,
            priority=draft.priority if body.priority is None else body.priority,
            tags=[tag for tag in (*draft.tags, *body.tags) if tag],
            source="import",
        )
        try:
            added = await pool.add(entry)
        except Muse2APIError as exc:
            errors.append({"index": index, "line": draft.line, "reason": exc.message})
            continue
        known[_dedupe_key(added)] = added
        created += 1
        touched.append(added)
    bound = await _auto_bind(svc, touched) if body.auto_bind else 0
    return {
        "kind": "proxy",
        "format": result.format,
        "created": created,
        "skipped": skipped,
        "updated": updated,
        "bound": bound,
        "errors": errors,
    }


@router.post("/import/commit")
async def import_commit(body: ImportCommit,
                        svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    """Persist a parsed proxy list; the text is re-parsed, never trusted from preview."""
    return await _commit(svc, body)


@router.post("/proxies/import")
async def import_proxies(body: ProxyImportCommit,
                         svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    """Shortcut for ``POST /admin/import/commit`` with ``kind="proxy"``."""
    return await _commit(svc, body)
