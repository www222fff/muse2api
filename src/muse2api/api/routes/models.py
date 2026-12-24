import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends

from ...core.models import (
    ALIASES,
    CHAT_CONTEXT_WINDOW_INLINE,
    CHAT_CONTEXT_WINDOW_OVERFLOW,
    CHAT_MAX_OUTPUT_TOKENS,
    MODELS,
    ModelKind,
)
from ...services.container import Services
from ..deps import get_services, require_api_key

router = APIRouter(tags=["models"], dependencies=[Depends(require_api_key)])

_CREATED = int(time.time())


def _chat_limits(kind: ModelKind, *, overflow_enabled: bool) -> dict[str, int]:
    if kind != "chat":
        return {}
    context = CHAT_CONTEXT_WINDOW_OVERFLOW if overflow_enabled else CHAT_CONTEXT_WINDOW_INLINE
    return {
        "context_window": context,
        "context_length": context,
        "max_output_tokens": CHAT_MAX_OUTPUT_TOKENS,
    }


@router.get("/v1/models")
async def list_models(svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    overflow_enabled = svc.settings.overflow_threshold_chars > 0
    data: list[dict[str, Any]] = [
        {
            "id": m.id,
            "object": "model",
            "created": _CREATED,
            "owned_by": m.owned_by,
            "kind": m.kind,
            **_chat_limits(m.kind, overflow_enabled=overflow_enabled),
        }
        for m in MODELS.values()
    ]
    data += [
        {
            "id": alias,
            "object": "model",
            "created": _CREATED,
            "owned_by": "muse",
            "kind": MODELS[target].kind,
            "alias_of": target,
            **_chat_limits(MODELS[target].kind, overflow_enabled=overflow_enabled),
        }
        for alias, target in ALIASES.items()
    ]
    return {"object": "list", "data": data}
