"""Admin endpoints for interactive authorization in an account's Ant profile."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from fastapi.responses import Response

from ...errors import InvalidRequest, NotFound
from ...services.container import Services
from ...services.login import AWAITING_HUMAN
from ..deps import get_services, require_admin_key
from ..schemas import LoginRequest

log = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin_key)])


@router.post("/accounts/{account_id}/login")
async def start_login(account_id: str, body: LoginRequest,
                      svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    """Queue a login task for ``account_id``; the task runs in the background."""
    task = await svc.logins.dispatch(account_id, mode=body.mode)
    return {"task": task.public()}


@router.get("/logins")
async def list_logins(svc: Annotated[Services, Depends(get_services)],
                      account_id: str | None = None,
                      limit: int = 50) -> dict[str, Any]:
    tasks = svc.logins.all()
    if account_id:
        tasks = [t for t in tasks if t.account_id == account_id]
    return {"data": [t.public() for t in tasks[: max(1, min(limit, 200))]]}


@router.get("/environments")
async def list_environments(
    svc: Annotated[Services, Depends(get_services)],
) -> dict[str, Any]:
    """Ant profiles and Ant health, mapped back to the accounts that own them.

    Never raises for an unreachable Ant: the dashboard needs to render the problem.
    """
    settings = svc.settings
    if settings.browser_backend != "ant":
        return {
            "backend": settings.browser_backend,
            "ant": {"ok": False, "error": "backend_not_ant"},
            "data": [],
        }
    from ...drivers.browser.ant_client import AntClient, AntClientError

    client = AntClient(
        settings.ant_api_url,
        api_key=settings.ant_api_key,
        header=settings.ant_api_header,
    )
    try:
        health = await client.health()
        profiles = await client.list_profiles()
    except AntClientError as exc:
        return {
            "backend": "ant",
            "ant": {"ok": False, "error": str(exc), "status": exc.status},
            "data": [],
        }
    owners = {
        acc.ant_profile_id: acc.id for acc in svc.pool.all() if acc.ant_profile_id
    }
    items = []
    for profile in profiles:
        profile_id = str(profile.get("profileId") or profile.get("id") or "")
        items.append({
            "id": profile_id,
            "name": profile.get("profileName") or profile.get("name") or "",
            "proxy_id": profile.get("proxyId") or "",
            "core_id": profile.get("coreId") or "",
            "account_id": owners.get(profile_id, ""),
        })
    return {"backend": "ant", "ant": {"ok": True, "health": health}, "data": items}


@router.get("/logins/{task_id}")
async def get_login(task_id: str, svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    return {"task": svc.logins.get(task_id).public()}


@router.post("/logins/{task_id}/cancel")
async def cancel_login(task_id: str,
                       svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    return {"task": (await svc.logins.cancel(task_id)).public()}


@router.get("/logins/{task_id}/screenshot")
async def login_screenshot(task_id: str,
                           svc: Annotated[Services, Depends(get_services)]) -> Response:
    """Latest screenshot of a login task's page (for the manual handoff)."""
    task = svc.logins.get(task_id)
    if task.state != AWAITING_HUMAN or not task.screenshot_path:
        raise NotFound("this task has no screenshot yet")
    path = await asyncio.to_thread(Path(task.screenshot_path).resolve)
    shots = await asyncio.to_thread((Path(svc.settings.data_dir) / "login_shots").resolve)
    if shots not in path.parents:
        # Defensive: a stored path must never point outside the shots directory.
        raise InvalidRequest("screenshot path is outside the shots directory")
    try:
        image = await asyncio.to_thread(path.read_bytes)
    except FileNotFoundError as exc:
        raise NotFound("screenshot file is gone") from exc
    if task.state != AWAITING_HUMAN:
        raise NotFound("this login task is no longer waiting")
    return Response(image, media_type="image/png", headers={"Cache-Control": "private, no-store"})


@router.get("/credentials")
async def list_credentials(svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    """Stored login credentials, secrets masked (mailbox/2FA presence only)."""
    return {"data": svc.credentials.public_view()}
