"""Compare a browser's observed exit with the account's verified proxy exit."""

from __future__ import annotations

import asyncio
import contextlib
import json
from urllib.parse import urlsplit

from ...accounts.proxies import parse_exit_ip
from ...errors import ProxyUnavailable
from .backends import Engine
from .cdp import CDPSession


async def verify_browser_exit(engine: Engine, echo_url: str, expected: str | None) -> None:
    if not expected:
        raise ProxyUnavailable("proxy exit IP has not been verified")
    params = {"url": "about:blank"}
    if engine.context_id:
        params["browserContextId"] = engine.context_id
    target = await engine.browser.send("Target.createTarget", params)
    target_id = target["targetId"]
    authority = urlsplit(engine.ws_url).netloc
    session = None
    try:
        session = await CDPSession.connect(f"ws://{authority}/devtools/page/{target_id}")
        response = await session.send("Page.navigate", {"url": echo_url})
        if response.get("errorText"):
            raise ProxyUnavailable("browser exit IP could not be verified")
        script = (
            f"location.href === new URL({json.dumps(echo_url)}).href && "
            "document.readyState === 'complete' ? document.body?.innerText : null"
        )
        for _ in range(30):
            text = await session.evaluate(script, timeout=2)
            if isinstance(text, str) and text.strip():
                if parse_exit_ip(text) == expected:
                    return
                raise ProxyUnavailable("browser exit IP does not match the bound proxy")
            await asyncio.sleep(0.2)
        raise ProxyUnavailable("browser exit IP could not be verified")
    finally:
        if session is not None:
            with contextlib.suppress(Exception):
                await session.close()
        with contextlib.suppress(Exception):
            await engine.browser.send("Target.closeTarget", {"targetId": target_id}, timeout=2)
