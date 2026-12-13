from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from muse2api.core.prompt import flatten_messages, followup_text
from muse2api.core.tools import (
    AGENT_STEP_INSTRUCTIONS,
    AGENT_STEP_PREAMBLE,
    extract_tool_calls,
    format_tools_prompt,
)


def test_format_tools_prompt():
    tools = [
        {
            "type": "function",
            "function": {
                "name": "terminal",
                "description": "Execute a shell command",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string", "description": "The command to run"},
                    },
                    "required": ["command"],
                },
            },
        },
    ]
    prompt = format_tools_prompt(tools)
    assert "terminal" in prompt
    assert "Execute a shell command" in prompt
    assert "- terminal(command: string) — Execute a shell command" in prompt
    assert "  - command: The command to run" in prompt
    assert prompt.startswith("[Functions the program can run]")


def test_format_tools_prompt_compact_nested_schema():
    tools = [{
        "type": "function",
        "function": {
            "name": "create_ticket",
            "description": "Create a ticket",
            "parameters": {
                "type": "object",
                "properties": {
                    "priority": {"type": "string", "enum": ["low", "high"]},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "owner": {
                        "type": "object",
                        "properties": {"id": {"type": "integer"}, "name": {"type": "string"}},
                        "required": ["id"],
                    },
                    "due": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                },
                "required": ["priority", "owner"],
            },
        },
    }]
    prompt = format_tools_prompt(tools)
    assert 'priority: "low"|"high"' in prompt
    assert "tags?: array<string>" in prompt
    assert "owner: object{id: integer, name?: string}" in prompt
    assert "due?: string|null" in prompt


def test_extract_tool_calls_xml():
    text = (
        "I will check the git history.\n"
        "<tool_call>\n"
        '{"name": "terminal", "arguments": {"command": "git log -5"}}\n'
        "</tool_call>"
    )
    calls, remaining = extract_tool_calls(text, ["terminal"])
    assert calls is not None
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "terminal"
    args = json.loads(calls[0]["function"]["arguments"])
    assert args["command"] == "git log -5"
    assert remaining == "I will check the git history."


def test_extract_tool_calls_json_block():
    text = (
        "Let me run that command for you:\n"
        "```json\n"
        "{\n"
        '  "tool_calls": [\n'
        '    {"name": "terminal", "arguments": {"command": "git status"}}\n'
        "  ]\n"
        "}\n"
        "```"
    )
    calls, remaining = extract_tool_calls(text, ["terminal"])
    assert calls is not None
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "terminal"
    args = json.loads(calls[0]["function"]["arguments"])
    assert args["command"] == "git status"
    assert remaining == "Let me run that command for you:"


def test_extract_tool_calls_multiple_xml_blocks():
    text = (
        "<tool_call>"
        '{"name": "terminal", "arguments": {"command": "git status"}}'
        "</tool_call>\n"
        "prefix text\n"
        "<tool_call>"
        '{"name": "read_file", "arguments": {"path": "README.md"}}'
        "</tool_call>"
    )
    calls, remaining = extract_tool_calls(text, ["terminal", "read_file"])
    assert calls is not None
    assert len(calls) == 2
    assert calls[0]["function"]["name"] == "terminal"
    assert calls[1]["function"]["name"] == "read_file"
    assert remaining == "prefix text"


def test_extract_tool_calls_unclosed_xml_ignored():
    """A trailing unclosed <tool_call> must not shadow later valid blocks."""
    text = (
        "<tool_call>"
        '{"name": "terminal", "arguments": {"command": "git log"}}'
        "</tool_call>\n"
        "<tool_call>unfinished"
    )
    calls, _ = extract_tool_calls(text, ["terminal"])
    assert calls is not None
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "terminal"


def test_extract_tool_calls_xml_bad_json_skipped():
    """Blocks with invalid JSON are ignored; valid blocks still return."""
    text = (
        "<tool_call>not-json</tool_call>\n"
        "<tool_call>"
        '{"name": "terminal", "arguments": {"command": "pwd"}}'
        "</tool_call>"
    )
    calls, remaining = extract_tool_calls(text, ["terminal"])
    assert calls is not None
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "terminal"
    # Matched <tool_call> blocks are removed wholesale, valid or not.
    assert remaining is None


def test_extract_tool_calls_xml_whitespace_padding():
    text = (
        "<tool_call>\n\n"
        '{"name": "terminal", "arguments": {"command": "ls"}}'
        "\n\n</tool_call>"
    )
    calls, _ = extract_tool_calls(text, ["terminal"])
    assert calls is not None
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "terminal"


def test_extract_tool_calls_multiple_json_blocks():
    text = (
        "```json\n"
        '{"tool_calls": [{"name": "terminal", "arguments": {"command": "git status"}}]}\n'
        "```\n"
        "between\n"
        "```json\n"
        '{"tool_calls": [{"name": "read_file", "arguments": {"path": "README.md"}}]}\n'
        "```"
    )
    calls, remaining = extract_tool_calls(text, ["terminal", "read_file"])
    assert calls is not None
    assert len(calls) == 2
    assert calls[0]["function"]["name"] == "terminal"
    assert calls[1]["function"]["name"] == "read_file"
    assert remaining == "between"


def test_extract_tool_calls_unclosed_json_fence_ignored():
    text = (
        "```json\n"
        '{"tool_calls": [{"name": "terminal", "arguments": {"command": "pwd"}}]}\n'
        "```\n"
        "```json\nunfinished"
    )
    calls, _ = extract_tool_calls(text, ["terminal"])
    assert calls is not None
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "terminal"


def test_extract_tool_calls_mixed_fence_and_xml_in_order():
    text = (
        "<tool_call>{\"name\": \"terminal\", \"arguments\": {\"command\": \"pwd\"}}</tool_call>\n"
        "then\n"
        "```json\n"
        '{"tool_calls": [{"name": "read_file", "arguments": {"path": "README.md"}}]}\n'
        "```"
    )
    calls, remaining = extract_tool_calls(text, ["terminal", "read_file"])
    assert calls is not None
    assert [c["function"]["name"] for c in calls] == ["terminal", "read_file"]
    assert remaining == "then"


def test_extract_tool_calls_bare_json():
    text = '{"name": "bash", "arguments": {"command": "ls -la"}}'
    calls, remaining = extract_tool_calls(text, ["terminal"])
    assert calls is not None
    assert len(calls) == 1
    # 'bash' mapped to 'terminal' via alias
    assert calls[0]["function"]["name"] == "terminal"
    assert remaining is None


def test_flatten_messages_with_tools():
    messages = [
        {"role": "user", "content": "What is the git status?"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "terminal", "arguments": '{"command": "git status"}'},
                },
            ],
        },
        {"role": "tool", "name": "terminal", "content": "On branch main\nnothing to commit"},
    ]
    tools = [
        {
            "type": "function",
            "function": {"name": "terminal", "description": "Run shell command"},
        },
    ]
    flat = flatten_messages(messages, tools=tools)
    assert "[Functions the program can run]" in flat.text
    assert '{"tool_calls": [{"name": "terminal", "arguments": {"command": "git status"}}]}' in flat.text
    assert "<tool_call>" not in flat.text
    assert "[Tool Output (terminal)]" in flat.text
    assert "[Function output]" not in flat.text
    assert "On branch main" in flat.text


def test_extract_tool_calls_drops_page_language_label():
    """The muse.ai page renders the fence language as a header label line."""
    text = 'json\n\n```\n{"tool_calls": [{"name": "terminal", "arguments": {"command": "ls"}}]}\n```'
    calls, remaining = extract_tool_calls(text, ["terminal"])
    assert calls is not None and calls[0]["function"]["name"] == "terminal"
    assert remaining is None


_INLINE_CALL = (
    '{"tool_calls": [{"name": "terminal", "arguments": {"command": '
    '"sleep 60; ssh 192.0.2.10 \\"docker exec db psql -c \'SELECT 1;\'\\"", "timeout": 120}}]}'
)


@pytest.mark.parametrize("text", [
    f"`json {_INLINE_CALL}`",          # one-line ```json {...}``` rendered as inline code
    f"```json {_INLINE_CALL}```",
    f"json {_INLINE_CALL}",
])
def test_extract_tool_calls_inline_code_fence(text: str):
    calls, remaining = extract_tool_calls(text, ["terminal"])
    assert calls is not None and len(calls) == 1
    args = json.loads(calls[0]["function"]["arguments"])
    assert args["command"].startswith("sleep 60; ssh 192.0.2.10")
    assert args["timeout"] == 120
    assert remaining is None


def test_extract_tool_calls_inline_keeps_surrounding_text():
    calls, remaining = extract_tool_calls(f"Waiting for the worker. `json {_INLINE_CALL}`", ["terminal"])
    assert calls is not None
    assert remaining == "Waiting for the worker."


def test_braces_in_prose_without_tool_calls_stay_text():
    text = 'The config looks like {"a": 1} and nothing else.'
    assert extract_tool_calls(text, ["terminal"]) == (None, text)


def test_extract_tool_calls_keeps_real_text_before_block():
    text = 'Checking now.\njson\n```\n{"name": "terminal", "arguments": {"command": "ls"}}\n```'
    calls, remaining = extract_tool_calls(text, ["terminal"])
    assert calls is not None
    assert remaining == "Checking now."


_TERMINAL = [{"type": "function", "function": {"name": "terminal", "description": "Run shell command"}}]


def test_tools_prompt_is_framed_in_third_person():
    """muse.ai's own persona rejects "You are X with tools"; the client's system
    prompt must be quoted as the agent's instructions, not addressed to muse."""
    flat = flatten_messages([
        {"role": "system", "content": "You are Nova, an operations assistant."},
        {"role": "user", "content": "Run hostname on the server."},
    ], tools=_TERMINAL)
    text = flat.text
    assert text.startswith(AGENT_STEP_PREAMBLE)
    assert "<system_instructions>" not in text
    assert "[Agent instructions]\nYou are Nova, an operations assistant." in text
    assert "[User]\nRun hostname on the server." in text
    order = [text.index(s) for s in (
        "[Agent instructions]", "[Functions the program can run]",
        "[Conversation the program is handling]", "[Next step]")]
    assert order == sorted(order)


def test_tools_prompt_repeats_rule_after_conversation():
    flat = flatten_messages([{"role": "user", "content": "x" * 5000}], tools=_TERMINAL)
    tail = flat.text[flat.text.index("x" * 5000) + 5000:]
    assert tail.strip().startswith("[Next step]")
    assert '{"tool_calls": [' in tail
    assert flat.text.endswith(AGENT_STEP_INSTRUCTIONS)


def test_tools_prompt_labels_agent_turns():
    flat = flatten_messages([
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "again"},
    ], tools=_TERMINAL)
    assert "[Agent]\nhello" in flat.text
    assert "[Assistant]" not in flat.text


def test_prompt_without_tools_is_unchanged():
    flat = flatten_messages([
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hi"},
    ])
    assert flat.text == "<system_instructions>\nbe brief\n</system_instructions>\n\nhi"
    assert AGENT_STEP_PREAMBLE not in flat.text


def test_tool_requests_never_continue_a_thread(
    client: TestClient, auth: dict[str, str], monkeypatch: pytest.MonkeyPatch,
):
    """A continued thread gets only the new user text, losing the framing."""
    seen: list[Any] = []

    async def mock_stream(account, req):
        seen.append(req)
        yield "done"

    monkeypatch.setattr(getattr(client.app, "state").services.gateway.driver, "chat_stream", mock_stream)
    msgs = [{"role": "user", "content": "hi"}]
    client.post("/v1/chat/completions", headers=auth,
                json={"messages": msgs, "user": "u1", "tools": _TERMINAL})
    client.post("/v1/chat/completions", headers=auth, json={"messages": msgs, "user": "u1"})
    assert seen[0].conversation_hint is None
    assert seen[1].conversation_hint is not None


def test_extract_tool_calls_four_backtick_fence():
    text = (
        "json\n\n````\n"
        '{"tool_calls": [{"name": "write_file", "arguments": '
        '{"path": "README.md", "content": "Example:\\n```py\\nprint(1)\\n```"}}]}\n'
        "````"
    )
    calls, remaining = extract_tool_calls(text, ["write_file"])
    assert calls is not None
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "write_file"
    args = json.loads(calls[0]["function"]["arguments"])
    assert "```py" in args["content"]
    assert remaining is None


def test_followup_text_never_skips_tool_turns():
    prev = [("user", "check status")]
    incoming = [
        ("user", "check status"),
        ("assistant", '{"tool_calls": [{"name": "terminal", "arguments": {}}]}'),
        ("tool", "[Tool Output (terminal)]\nok"),
        ("user", "summarize that"),
    ]
    assert followup_text(prev, incoming) is None


@pytest.mark.parametrize("tool_choice,expected", [
    ("required", "You must call at least one listed function next."),
    ({"type": "function", "function": {"name": "terminal"}}, "You must call `terminal` next."),
])
def test_tool_choice_required_is_in_final_instructions(tool_choice, expected):
    flat = flatten_messages(
        [{"role": "user", "content": "x" * 5000}], tools=_TERMINAL, tool_choice=tool_choice,
    )
    tail = flat.text[flat.text.index("[Next step]"):]
    assert expected in tail
    assert "Otherwise" not in tail


def test_api_tool_choice_none_suppresses_tools(
    client: TestClient, auth: dict[str, str], monkeypatch: pytest.MonkeyPatch,
):
    captured: list[Any] = []

    async def mock_complete(account, req):
        captured.append(req)
        return "45"

    monkeypatch.setattr(getattr(client.app, "state").services.gateway.driver, "chat_complete", mock_complete)
    r = client.post("/v1/chat/completions", headers=auth, json={
        "messages": [{"role": "user", "content": "What is 15 * 3?"}],
        "tools": [{"type": "function", "function": {"name": "terminal"}}],
        "tool_choice": "none",
        "user": "u1",
    })
    assert r.status_code == 200
    body = r.json()
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["choices"][0]["message"]["content"] == "45"
    assert [req.prompt for req in captured] == ["What is 15 * 3?"]
    # tool_choice="none" is a plain chat request, so thread affinity still applies.
    assert captured[0].conversation_hint is not None


def test_api_tool_calling_non_stream(client: TestClient, auth: dict[str, str], monkeypatch: pytest.MonkeyPatch):
    async def mock_stream(account, req):
        yield '<tool_call>{"name": "terminal", "arguments": {"command": "git status"}}</tool_call>'

    monkeypatch.setattr(getattr(client.app, "state").services.gateway.driver, "chat_stream", mock_stream)
    r = client.post("/v1/chat/completions", headers=auth, json={
        "messages": [{"role": "user", "content": "git status"}],
        "tools": [{"type": "function", "function": {"name": "terminal"}}],
    })
    assert r.status_code == 200
    body = r.json()
    assert body["choices"][0]["finish_reason"] == "tool_calls"
    assert body["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "terminal"


def test_api_tool_calling_stream(client: TestClient, auth: dict[str, str], monkeypatch: pytest.MonkeyPatch):
    async def mock_stream(account, req):
        yield '<tool_call>{"name": "terminal", "arguments": {"command": "git log"}}</tool_call>'

    monkeypatch.setattr(getattr(client.app, "state").services.gateway.driver, "chat_stream", mock_stream)
    with client.stream("POST", "/v1/chat/completions", headers=auth, json={
        "messages": [{"role": "user", "content": "git log"}],
        "tools": [{"type": "function", "function": {"name": "terminal"}}],
        "stream": True,
    }) as r:
        assert r.status_code == 200
        lines = [ln[6:] for ln in r.iter_lines() if ln.startswith("data: ")]
    chunks = [json.loads(x) for x in lines[:-1]]
    assert any(c["choices"] and c["choices"][0]["finish_reason"] == "tool_calls" for c in chunks)
    assert any(c["choices"] and "tool_calls" in c["choices"][0]["delta"] for c in chunks)


DISPATCH_TOOLS = ["terminal", "tool_search", "tool_describe", "tool_call"]


def test_unlisted_function_goes_through_dispatcher():
    text = 'json\n\n```\n{"tool_calls": [{"name": "cronjob_manage", "arguments": {"action": "list"}}]}\n```'
    calls, remaining = extract_tool_calls(text, DISPATCH_TOOLS)
    assert remaining is None
    assert calls is not None and len(calls) == 1
    assert calls[0]["function"]["name"] == "tool_call"
    assert json.loads(calls[0]["function"]["arguments"]) == {
        "calls": [{"name": "cronjob_manage", "arguments": {"action": "list"}}],
    }


def test_listed_and_unlisted_functions_mixed():
    text = '```json\n{"tool_calls": [{"name": "terminal", "arguments": {"command": "ls"}}, ' \
           '{"name": "cronjob_manage", "arguments": {}}, {"name": "todo", "arguments": {"a": 1}}]}\n```'
    calls, _ = extract_tool_calls(text, DISPATCH_TOOLS)
    assert calls is not None
    assert [c["function"]["name"] for c in calls] == ["terminal", "tool_call"]
    assert [c["name"] for c in json.loads(calls[1]["function"]["arguments"])["calls"]] == [
        "cronjob_manage", "todo",
    ]


def test_unlisted_function_without_dispatcher_stays_text():
    text = '```json\n{"tool_calls": [{"name": "cronjob_manage", "arguments": {}}]}\n```'
    calls, remaining = extract_tool_calls(text, ["terminal"])
    assert calls is None
    assert remaining == text
