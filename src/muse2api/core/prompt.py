"""Convert OpenAI-style message lists into a single prompt for the muse web chat.

Patched to render tool-enabled conversations as an offline text-to-JSON
dialogue continuation transcript, avoiding Muse Spark tool refusals, built-in
web-search/VM hijacking, and Markdown quote-escaping corruption.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, cast

from .tools import format_tools_prompt

ROLE_LABELS = {
    "system": "System",
    "developer": "System",
    "user": "User",
    "assistant": "Assistant",
    "tool": "Tool Result",
}


@dataclass
class FlatPrompt:
    text: str
    images: list[str] = field(default_factory=list[str])
    """Image references (data URLs or http(s) URLs) found in the messages, in order."""


def _part_text(part: dict[str, Any]) -> str:
    """Plain text of a single content part (empty for non-text parts)."""
    if part.get("type") in ("text", "input_text", "output_text"):
        return part.get("text", "")
    return ""


def _part_image_ref(part: dict[str, Any]) -> list[str]:
    """Image reference URLs carried by a content part (empty when none)."""
    if part.get("type") not in ("image_url", "input_image"):
        return []
    ref = part.get("image_url")
    if isinstance(ref, dict):
        ref = cast(dict[str, Any], ref).get("url")
    return [ref] if ref else []


def _content_to_text(content: Any, images: list[str]) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            parts.append(str(part))
            continue
        p = cast(dict[str, Any], part)
        images.extend(_part_image_ref(p))
        parts.append(_part_text(p))
    return "\n".join(p for p in parts if p)


def _tool_call_obj(tc: Any) -> dict[str, Any] | None:
    """Extract a normalized {name, arguments} dict from an OpenAI tool_call entry."""
    if not isinstance(tc, dict):
        return None
    fn = cast(dict[str, Any], tc).get("function", {})
    fn_dict = cast(dict[str, Any], fn) if isinstance(fn, dict) else None
    if fn_dict is None:
        return None
    name = str(fn_dict.get("name", ""))
    raw_args = fn_dict.get("arguments", "{}")
    if isinstance(raw_args, str):
        try:
            args: Any = json.loads(raw_args)
        except (ValueError, TypeError):
            args = raw_args
    else:
        args = raw_args
    return {"name": name, "arguments": args}


def _message_to_text(msg: dict[str, Any], images: list[str]) -> str:
    content_text = _content_to_text(msg.get("content"), images).strip()
    role = msg.get("role", "user")
    tool_calls = msg.get("tool_calls")

    parts: list[str] = []
    if content_text:
        parts.append(content_text)

    if isinstance(tool_calls, list):
        calls = [c for tc in cast(list[Any], tool_calls) if (c := _tool_call_obj(tc)) is not None]
        if calls:
            parts.append(json.dumps({"tool_calls": calls}, ensure_ascii=False))

    if role == "tool":
        name = msg.get("name") or msg.get("tool_call_id") or "tool"
        prefix = f"[Tool Output ({name})]"
        return f"{prefix}\n" + "\n".join(parts)

    return "\n\n".join(parts)


def message_turns(messages: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Role/text pairs, using the same text extraction as ``flatten_messages``."""
    turns: list[tuple[str, str]] = []
    for msg in messages:
        text = _message_to_text(msg, []).strip()
        if text:
            turns.append((msg.get("role", "user"), text))
    return turns


def followup_text(previous: list[tuple[str, str]], incoming: list[tuple[str, str]]) -> str | None:
    """Text to send when ``incoming`` continues a conversation already on the page.

    Returns only the new user text. ``None`` means the histories do not line up, so the
    caller must open a fresh thread and send the full prompt instead.

    Never skips ``tool`` turns: if new tool outputs were appended, returns ``None`` so
    the full prompt including the tool results is sent.
    """
    if not previous or len(incoming) <= len(previous):
        return None
    if incoming[: len(previous)] != list(previous):
        return None
    extra = list(incoming[len(previous) :])
    while extra and extra[0][0] == "assistant":
        extra = extra[1:]
    user_text: list[str] = []
    for role, text in extra:
        if role != "user":
            return None
        user_text.append(text)
    return "\n\n".join(user_text) or None


def _is_verbatim_single_turn(turns: list[tuple[str, str]], tool_section: str) -> bool:
    """A lone user turn without tools or workspace context is sent verbatim."""
    return (
        len(turns) == 1
        and turns[0][0] == "user"
        and not tool_section
    )


def _render_blocks(turns: list[tuple[str, str]]) -> list[str]:
    """Render standard multi-turn prompt blocks (no tools)."""
    blocks: list[str] = []
    for role, text in turns:
        label = ROLE_LABELS.get(role, role.title())
        blocks.append(f"[{label}]\n{text}")

    blocks.append(
        "[Instruction]\n"
        "Continue the conversation above and reply as the Assistant to the last User message. "
        "Output only the reply.",
    )
    return blocks


def _render_tool_transcript(
    messages: list[dict[str, Any]],
    images: list[str],
    tool_section: str,
) -> str:
    """Render a tool-enabled conversation as a self-contained offline transcript."""
    lines: list[str] = []
    for msg in messages:
        role = msg.get("role", "user")
        content_text = _content_to_text(msg.get("content"), images).strip()
        tool_calls = msg.get("tool_calls")

        if role in ("system", "developer"):
            if content_text:
                lines.append(f"SYSTEM: {content_text}")
        elif role == "user":
            if content_text:
                lines.append(f"USER: {content_text}")
        elif role == "assistant":
            if content_text:
                lines.append(f"ASSISTANT: {content_text}")
            if isinstance(tool_calls, list):
                calls = [
                    c for tc in cast(list[Any], tool_calls)
                    if (c := _tool_call_obj(tc)) is not None
                ]
                if calls:
                    lines.append(
                        "ASSISTANT_JSON: "
                        + json.dumps({"tool_calls": calls}, ensure_ascii=False),
                    )
        elif role == "tool":
            name = msg.get("name") or msg.get("tool_call_id") or "tool"
            lines.append(f"OBSERVATION ({name}): {content_text}")
        elif content_text:
            lines.append(f"{role.upper()}: {content_text}")

    if not lines:
        return ""

    transcript = "\n".join(lines)
    return f'{tool_section}\n\nTranscript:\n"""\n{transcript}\n"""'


def flatten_messages(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
) -> FlatPrompt:
    images: list[str] = []

    if tools:
        tool_section = format_tools_prompt(tools, tool_choice=tool_choice)
        rendered = _render_tool_transcript(messages, images, tool_section)
        return FlatPrompt(text=rendered, images=images)

    turns: list[tuple[str, str]] = []
    for msg in messages:
        role = msg.get("role", "user")
        text = _message_to_text(msg, images).strip()
        if text:
            turns.append((role, text))

    if not turns:
        return FlatPrompt(text="", images=images)

    system = [text for role, text in turns if role in ("system", "developer")]
    rest = [(role, text) for role, text in turns if role not in ("system", "developer")]
    instructions = ""
    if system:
        instructions = "<system_instructions>\n" + "\n\n".join(system) + "\n</system_instructions>"

    if not rest:
        return FlatPrompt(text=instructions, images=images)

    if _is_verbatim_single_turn(rest, ""):
        body = rest[0][1]
    else:
        body = "\n\n".join(_render_blocks(rest))
    return FlatPrompt(text=f"{instructions}\n\n{body}" if instructions else body, images=images)
