"""Background session keepalive.

muse.ai sessions expire unless refreshed; this loop periodically asks the active
driver to renew each account and merges refreshed cookies back into the pool.
Drivers that do not support renewal simply raise ``FeatureNotImplemented`` and
the loop skips them.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from ..drivers.base import MuseDriver
from ..errors import AccountConflict, FeatureNotImplemented, NotFound, UpstreamAuthError
from .model import AccountStatus
from .pool import AccountPool, note_wake

log = logging.getLogger(__name__)


async def renew_account(pool: AccountPool, driver: MuseDriver, account_id: str) -> dict[str, Any]:
    try:
        async with pool.maintain(account_id) as acc:
            if acc.status in (AccountStatus.PENDING, AccountStatus.INVALID):
                return {"ok": False, "error": "session_authorization_required"}
            try:
                info = await driver.renew_session(acc)
            except UpstreamAuthError:
                acc.status = AccountStatus.INVALID
                acc.session_checked_at = time.time()
                acc.last_error = "upstream_auth_failed"
                await pool.upsert(acc)
                log.info("account %s: %s", acc.id, acc.last_error)
                return {"ok": False, "error": acc.last_error}
            except FeatureNotImplemented as exc:
                return {"ok": False, "error": exc.message}
            except Exception:
                acc.session_checked_at = time.time()
                acc.last_error = "session_check_unavailable"
                await pool.upsert(acc)
                log.info("account %s: %s", acc.id, acc.last_error)
                return {"ok": False, "error": acc.last_error}

            acc.session_checked_at = time.time()
            if not info.ok:
                acc.status = AccountStatus.PENDING
                acc.last_error = "session_not_confirmed"
                await pool.upsert(acc)
                return {"ok": False, "error": acc.last_error}
            acc.cookies.update(info.cookies)
            acc.cookie_expires.update(info.cookie_expires)
            acc.meta.update(info.meta)
            acc.meta["renewed_at"] = acc.session_checked_at
            note_wake(acc, info.meta)
            await pool.upsert(acc)
            return {"ok": True, "meta": info.meta}
    except NotFound:
        return {"ok": False, "error": "not found"}
    except AccountConflict:
        return {"ok": False, "error": "account_conflict"}


async def keepalive_loop(pool: AccountPool, driver: MuseDriver, interval: float) -> None:
    log.info("keepalive loop started (interval=%ss)", interval)
    while True:
        await asyncio.sleep(interval)
        for acc in pool.all():
            if not acc.is_schedulable:
                continue
            try:
                result = await renew_account(pool, driver, acc.id)
                log.info("keepalive %s -> %s", acc.id, result.get("ok"))
            except Exception as exc:
                log.warning("keepalive failed for %s: %s", acc.id, type(exc).__name__)
