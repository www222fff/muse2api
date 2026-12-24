"""Tests for long-context prompt overflow (.txt attachments) and multi-bubble streaming."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from muse2api.accounts.model import Account
from muse2api.app import create_app
from muse2api.config import Settings
from muse2api.core.prompt import flatten_messages
from muse2api.drivers.base import ChatRequest, DriverCapabilities, InputImage, MuseDriver
from muse2api.drivers.browser import dom
from muse2api.drivers.browser.driver import BrowserDriver, _Tab

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file from disk.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
]


class _RecordingDriver(MuseDriver):
    name = "recording"
    requires_account = False
    capabilities = DriverCapabilities(chat=True)

    def __init__(self, reply: str = "ok") -> None:
        self.reply = reply
        self.requests: list[ChatRequest] = []

    async def chat_stream(self, account: Account, req: ChatRequest) -> AsyncIterator[str]:
        self.requests.append(req)
        yield self.reply


# ----------------------------------------------------------- prompt overflow


def test_short_prompt_has_no_overflow_attachments():
    flat = flatten_messages([{"role": "user", "content": "hello"}])
    assert flat.text == "hello"
    assert flat.attachments == []
    assert flat.total_chars == 5


def test_overflow_disabled_when_threshold_zero():
    big = "x" * 20_000
    flat = flatten_messages(
        [
            {"role": "user", "content": big},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "next"},
        ],
        overflow_threshold_chars=0,
    )
    assert flat.attachments == []
    assert big in flat.text


def test_multi_turn_plain_overflow_offloads_earlier_history():
    chunk = "log line ok 1234567890\n" * 100  # 2,300 chars
    flat = flatten_messages(
        [
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": "Earlier fact: ALPHA_77\n" + chunk},
            {"role": "assistant", "content": "Stored ALPHA_77."},
            {"role": "user", "content": "Middle noise:\n" + chunk},
            {"role": "assistant", "content": "Noted."},
            {"role": "user", "content": "What was the earlier fact?"},
        ],
        overflow_threshold_chars=3_000,
        overflow_keep_recent_chars=500,
    )
    assert [att.filename for att in flat.attachments] == ["conversation_history.txt"]
    assert "<system_instructions>\nBe concise.\n</system_instructions>" in flat.text
    assert "conversation_history.txt" in flat.text
    assert "What was the earlier fact?" in flat.text
    assert "ALPHA_77" in flat.attachments[0].text
    assert "ALPHA_77" not in flat.text
    assert flat.total_chars == len(flat.text) + len(flat.attachments[0].text)
    assert flat.total_chars > 4_600


def test_multi_turn_tool_overflow_preserves_agent_step_framing():
    pad = "INFO build step ok\n" * 200  # 3,800 chars
    flat = flatten_messages(
        [
            {"role": "system", "content": "You are a coding agent."},
            {"role": "user", "content": "Target config is /etc/app.toml"},
            {"role": "assistant", "content": "Noted."},
            {"role": "tool", "name": "shell", "content": pad},
            {"role": "tool", "name": "shell", "content": pad},
            {"role": "user", "content": "Read the target config now."},
        ],
        tools=TOOLS,
        overflow_threshold_chars=5_000,
        overflow_keep_recent_chars=800,
    )
    assert [att.filename for att in flat.attachments] == ["conversation_history.txt"]
    assert "[Agent instructions]\nYou are a coding agent." in flat.text
    assert "read_file" in flat.text
    assert "Read the target config now." in flat.text
    assert "/etc/app.toml" in flat.attachments[0].text
    assert len(flat.text) < 3_500


def test_single_giant_turn_offloads_to_prompt_context_with_preview():
    giant = "HEAD_NEEDLE\n" + ("a" * 30_000) + "\nTAIL_NEEDLE"
    flat = flatten_messages(
        [{"role": "user", "content": giant}],
        overflow_threshold_chars=20_000,
        overflow_keep_recent_chars=10_000,
    )
    assert [att.filename for att in flat.attachments] == ["prompt_context.txt"]
    assert flat.attachments[0].text == giant
    assert "HEAD_NEEDLE" in flat.text
    assert "TAIL_NEEDLE" in flat.text
    assert "prompt_context.txt" in flat.text
    assert len(flat.text) < 15_000


def test_giant_final_tool_output_keeps_triggering_user_prompt_inline():
    old_pad = "OLD_LOG line\n" * 2_000  # 26,000 chars
    new_pad = "NEW_LOG line\n" * 1_000 + "\nERR_9042\n" + "NEW_LOG line\n" * 1_000
    flat = flatten_messages(
        [
            {"role": "system", "content": "You are a coding agent."},
            {"role": "user", "content": "Legacy path is /etc/legacy.conf"},
            {"role": "assistant", "content": "Noted."},
            {"role": "tool", "name": "shell", "content": old_pad},
            {"role": "user", "content": "Inspect big.log and report the error code."},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "shell", "arguments": '{"command": "cat big.log"}'},
                }],
            },
            {"role": "tool", "tool_call_id": "c1", "name": "shell", "content": new_pad},
        ],
        tools=TOOLS,
        overflow_threshold_chars=40_000,
        overflow_keep_recent_chars=20_000,
    )
    assert [att.filename for att in flat.attachments] == [
        "conversation_history.txt",
        "latest_turn.txt",
    ]
    assert "Inspect big.log and report the error code." in flat.text
    assert "/etc/legacy.conf" in flat.attachments[0].text
    assert "ERR_9042" in flat.attachments[1].text


# ------------------------------------------------ routes & settings wiring


def test_settings_load_overflow_env_vars(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MUSE2API_OVERFLOW_THRESHOLD_CHARS", "500000")
    monkeypatch.setenv("MUSE2API_OVERFLOW_KEEP_RECENT_CHARS", "150000")
    cfg = Settings(_env_file=None, data_dir=tmp_path)  # type: ignore[call-arg]
    assert cfg.overflow_threshold_chars == 500_000
    assert cfg.overflow_keep_recent_chars == 150_000


def test_chat_route_attaches_overflow_disables_affinity_and_reports_total_usage(
    tmp_path, auth,
):
    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=tmp_path,
        api_key="test-key",
        overflow_threshold_chars=2_000,
        overflow_keep_recent_chars=400,
    )
    driver = _RecordingDriver("FOUND_OK")
    with TestClient(create_app(cfg, driver)) as client:
        pad = "0123456789" * 400  # 4,000 chars
        r = client.post(
            "/v1/chat/completions",
            headers=auth,
            json={
                "model": "muse-spark-1.3",
                "user": "sticky-user",
                "messages": [
                    {"role": "user", "content": "Turn 1:\n" + pad},
                    {"role": "assistant", "content": "Ack 1."},
                    {"role": "user", "content": "Turn 2 question"},
                ],
            },
        )
    assert r.status_code == 200
    req = driver.requests[0]
    assert req.conversation_hint is None
    assert len(req.images) == 1
    assert req.images[0].filename == "conversation_history.txt"
    assert req.images[0].mime == "text/plain"
    assert pad.encode("utf-8") in req.images[0].data
    # Usage reflects full inline + attached chars, not only the shortened inline text.
    assert r.json()["usage"]["prompt_tokens"] >= 1_000


def test_chat_stream_include_usage_counts_overflow_attachment(tmp_path, auth):
    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=tmp_path,
        api_key="test-key",
        overflow_threshold_chars=2_000,
        overflow_keep_recent_chars=400,
    )
    driver = _RecordingDriver('```json\n{"tool_calls": [{"name": "read_file", "arguments": {"path": "/etc/x"}}]}\n```')
    pad = "0123456789" * 400
    with TestClient(create_app(cfg, driver)) as client:
        with client.stream(
            "POST",
            "/v1/chat/completions",
            headers=auth,
            json={
                "model": "muse-spark-1.3",
                "stream": True,
                "stream_options": {"include_usage": True},
                "tools": TOOLS,
                "messages": [
                    {"role": "user", "content": "Remember /etc/x\n" + pad},
                    {"role": "assistant", "content": "Noted."},
                    {"role": "user", "content": "Read /etc/x now."},
                ],
            },
        ) as r:
            assert r.status_code == 200
            events = [
                json.loads(line[6:])
                for line in r.iter_lines()
                if line.startswith("data: ") and line != "data: [DONE]"
            ]
    usage_events = [ev["usage"] for ev in events if ev.get("usage")]
    assert usage_events
    assert usage_events[-1]["prompt_tokens"] >= 1_000
    tool_chunks = [
        tc
        for ev in events
        for ch in ev.get("choices") or []
        for tc in (ch.get("delta") or {}).get("tool_calls") or []
    ]
    assert tool_chunks and tool_chunks[0]["function"]["name"] == "read_file"


def test_responses_route_attaches_overflow_and_reports_total_usage(tmp_path, auth):
    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=tmp_path,
        api_key="test-key",
        overflow_threshold_chars=2_000,
        overflow_keep_recent_chars=400,
    )
    driver = _RecordingDriver("RESP_OK")
    pad = "abcdefghij" * 400
    with TestClient(create_app(cfg, driver)) as client:
        r = client.post(
            "/v1/responses",
            headers=auth,
            json={
                "model": "muse-spark-1.3",
                "user": "sticky-resp-user",
                "input": [
                    {"role": "user", "content": "History:\n" + pad},
                    {"role": "assistant", "content": "Stored."},
                    {"role": "user", "content": "Summarize"},
                ],
            },
        )
    assert r.status_code == 200
    req = driver.requests[0]
    assert req.conversation_hint is None
    assert len(req.images) == 1
    assert req.images[0].filename == "conversation_history.txt"
    assert r.json()["usage"]["input_tokens"] >= 1_000


def test_models_endpoint_exposes_chat_context_limits(tmp_path, auth):
    # Overflow enabled (default) -> 1,000,000 context on chat models & chat aliases.
    cfg_on = Settings(_env_file=None, data_dir=tmp_path, api_key="test-key")  # type: ignore[call-arg]
    with TestClient(create_app(cfg_on, _RecordingDriver())) as client:
        models_on = {m["id"]: m for m in client.get("/v1/models", headers=auth).json()["data"]}
    assert models_on["muse-spark-1.3"]["context_window"] == 1_000_000
    assert models_on["muse-spark-1.3"]["context_length"] == 1_000_000
    assert models_on["muse-spark-1.3"]["max_output_tokens"] == 32_000
    assert models_on["gpt-4o"]["context_window"] == 1_000_000
    assert "context_window" not in models_on["muse-image"]
    assert "context_window" not in models_on["muse-video"]
    assert "context_window" not in models_on["dall-e-3"]

    # Overflow disabled (threshold=0) -> 150,000 inline context window.
    cfg_off = Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=tmp_path,
        api_key="test-key",
        overflow_threshold_chars=0,
    )
    with TestClient(create_app(cfg_off, _RecordingDriver())) as client:
        models_off = {m["id"]: m for m in client.get("/v1/models", headers=auth).json()["data"]}
    assert models_off["muse-spark-1.3"]["context_window"] == 150_000
    assert models_off["muse-spark-1.3"]["context_length"] == 150_000
    assert models_off["muse-spark-1.3"]["max_output_tokens"] == 32_000


# ------------------------------------ browser driver attachments & bubbles


def test_dom_agent_bubble_queries_exclude_user_messages_and_composer():
    for script in (dom.FRESH_THREAD, dom.CHAT_STATE, dom.LAST_BUBBLE_MEDIA):
        assert ".closest('.ms-auto')" in script
        assert ".closest('form')" in script


async def test_browser_attach_uses_explicit_filename_and_longer_settle_for_large_uploads(
    tmp_path, monkeypatch: pytest.MonkeyPatch,
):
    import muse2api.drivers.browser.driver as mod

    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def record_sleep(delay: float) -> None:
        sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(mod.asyncio, "sleep", record_sleep)

    evaluated: list[str] = []

    class _AttachSession:
        async def evaluate(self, expr: str, **_: Any) -> dict[str, Any]:
            evaluated.append(expr)
            return {"ok": True}

    drv = BrowserDriver(Settings(_env_file=None, data_dir=tmp_path))  # type: ignore[call-arg]
    tab = _Tab("a0", "ctx", "t", _AttachSession())  # type: ignore[arg-type]

    await drv._attach(
        tab,
        [
            InputImage(data=b"png", mime="image/png"),
            InputImage(data=b"x" * 250_000, mime="text/plain", filename="conversation_history.txt"),
        ],
    )
    assert len(evaluated) == 2
    assert '"input_0.png"' in evaluated[0]
    assert '"conversation_history.txt"' in evaluated[1]
    assert '"text/plain"' in evaluated[1]
    assert sleeps == [2.5]


class _MultiBubbleSession:
    def __init__(self, states: list[dict[str, Any]]) -> None:
        self.states = list(states)

    async def evaluate(self, expr: str, **_: Any) -> dict[str, Any]:
        if expr == dom.CHAT_STATE:
            return self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return {}


@pytest.fixture
def fast_browser_driver(tmp_path, monkeypatch: pytest.MonkeyPatch) -> BrowserDriver:
    import muse2api.drivers.browser.driver as mod

    real_sleep = asyncio.sleep
    monkeypatch.setattr(mod.asyncio, "sleep", lambda _s: real_sleep(0))
    return BrowserDriver(Settings(_env_file=None, data_dir=tmp_path))  # type: ignore[call-arg]


def _rig_states(
    driver: BrowserDriver, monkeypatch: pytest.MonkeyPatch, states: list[dict[str, Any]],
) -> None:
    tab = _Tab("a0", "ctx", "t", _MultiBubbleSession(states))  # type: ignore[arg-type]

    async def fake_begin(account: Account, req: ChatRequest):
        return tab, {"agentCount": 0, "lastText": ""}

    monkeypatch.setattr(driver, "_begin_chat", fake_begin)


async def test_browser_stream_handles_multi_bubble_followup_without_dropping_answer(
    fast_browser_driver: BrowserDriver, monkeypatch: pytest.MonkeyPatch,
):
    # Case 1: Bubble 1 streamed incrementally (already emitted to client) before Bubble 2 arrives.
    streamed_b1_states = [
        {"agentCount": 1, "lastText": "Checking", "generating": True, "tail": "", "attachments": []},
        {"agentCount": 1, "lastText": "Checking conversation_history.txt...", "generating": True, "tail": "", "attachments": []},
        {"agentCount": 2, "lastText": "HEAD_1 MID_2 TAIL_3", "generating": True, "tail": "", "attachments": []},
        {"agentCount": 2, "lastText": "HEAD_1 MID_2 TAIL_3", "generating": False, "tail": "", "attachments": []},
    ]
    req = ChatRequest(prompt="x", model="muse-chat")
    account = Account(id="a0")

    _rig_states(fast_browser_driver, monkeypatch, streamed_b1_states)
    streamed = "".join([d async for d in fast_browser_driver.chat_stream(account, req)])
    assert streamed == "Checking conversation_history.txt...\n\nHEAD_1 MID_2 TAIL_3"

    _rig_states(fast_browser_driver, monkeypatch, streamed_b1_states)
    completed = await fast_browser_driver.chat_complete(account, req)
    assert completed == "HEAD_1 MID_2 TAIL_3"

    # Case 2: Bubble 1 appeared in a single static snapshot (not yet emitted) before Bubble 2 arrives.
    static_b1_states = [
        {"agentCount": 1, "lastText": "Checking conversation_history.txt...", "generating": True, "tail": "", "attachments": []},
        {"agentCount": 2, "lastText": "HEAD_1 MID_2 TAIL_3", "generating": False, "tail": "", "attachments": []},
    ]
    _rig_states(fast_browser_driver, monkeypatch, static_b1_states)
    streamed_clean = "".join([d async for d in fast_browser_driver.chat_stream(account, req)])
    assert streamed_clean == "HEAD_1 MID_2 TAIL_3"


async def test_browser_stream_waits_through_long_vm_tool_step_while_generating(
    fast_browser_driver: BrowserDriver, monkeypatch: pytest.MonkeyPatch,
):
    # 60 unchanged polls (~9s) while generating=True (exceeds old STABLE_POLLS_FORCE=40)
    # before Muse emits the real answer in bubble 2.
    states = [
        {"agentCount": 1, "lastText": "Inspecting file...", "generating": True, "tail": "", "attachments": []}
        for _ in range(60)
    ] + [
        {"agentCount": 2, "lastText": "FINAL_ANSWER_42", "generating": False, "tail": "", "attachments": []},
    ]
    req = ChatRequest(prompt="x", model="muse-chat")
    account = Account(id="a0")

    _rig_states(fast_browser_driver, monkeypatch, states)
    completed = await fast_browser_driver.chat_complete(account, req)
    assert completed == "FINAL_ANSWER_42"
