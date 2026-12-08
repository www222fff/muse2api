from types import SimpleNamespace

import pytest

from muse2api.drivers.browser import egress
from muse2api.errors import ProxyUnavailable


@pytest.mark.parametrize("observed", ["203.0.113.15", "203.0.113.99"])
async def test_browser_exit_must_match_account_proxy(monkeypatch, observed):
    calls = []

    class FakeBrowser:
        async def send(self, method, params, **_kwargs):
            calls.append((method, params))
            return {"targetId": "probe"}

    class FakePage:
        async def send(self, method, params):
            calls.append((method, params))
            return {}

        async def evaluate(self, script, *, timeout):
            assert "http://echo.invalid/ip" in script
            return observed

        async def close(self):
            calls.append(("close", {}))

    async def connect(url):
        assert url == "ws://127.0.0.1:49152/devtools/page/probe"
        return FakePage()

    monkeypatch.setattr(egress.CDPSession, "connect", connect)
    engine = SimpleNamespace(browser=FakeBrowser(), context_id="owned-context",
                             ws_url="ws://127.0.0.1:49152/devtools/browser/instance")
    args = (engine, "http://echo.invalid/ip", "203.0.113.15")
    if observed == "203.0.113.15":
        await egress.verify_browser_exit(*args)
    else:
        with pytest.raises(ProxyUnavailable, match="does not match"):
            await egress.verify_browser_exit(*args)
    assert calls == [
        ("Target.createTarget", {"url": "about:blank", "browserContextId": "owned-context"}),
        ("Page.navigate", {"url": "http://echo.invalid/ip"}),
        ("close", {}),
        ("Target.closeTarget", {"targetId": "probe"}),
    ]
