import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from muse2api.api.deps import require_api_key


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": "Bearer LLM_invalid"},
        {"Authorization": "Bearer invalid", "User-Agent": "muse-build"},
    ],
)
def test_api_key_requires_a_configured_or_stored_key(
    client: TestClient, headers: dict[str, str],
) -> None:
    assert client.get("/v1/models", headers=headers).status_code == 401


def test_route_prefix_does_not_bypass_api_key(client: TestClient, auth: dict[str, str]) -> None:
    app: FastAPI = client.app  # type: ignore[assignment]

    @app.get("/muse-code/probe", dependencies=[Depends(require_api_key)])
    def probe() -> dict[str, bool]:
        return {"ok": True}

    assert client.get("/muse-code/probe").status_code == 401
    assert client.get("/muse-code/probe", headers=auth).status_code == 200
