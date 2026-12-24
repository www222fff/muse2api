"""Convert OpenAI-style message lists into a single prompt for the muse web chat.

muse.ai's web UI is a single text box, so multi-turn context and system prompts
are serialised into one message. Image parts are extracted separately so that
drivers can attach them as files.

For very long conversations (above ``overflow_threshold_chars``, default 350k
chars), older turns or an oversized final turn are automatically offloaded into
attached ``.txt`` files while keeping system instructions, tool schemas, and
the most recent turns inline. This avoids muse.ai's ~700k-char textarea limit
and lets clients use up to ~1M-token conversations.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, cast

from .tools import AGENT_STEP_PREAMBLE, agent_step_instructions, format_tools_prompt

log = logging.getLogger(__name__)

DEFAULT_OVERFLOW_THRESHOLD_CHARS = 350_000
DEFAULT_OVERFLOW_KEEP_RECENT_CHARS = 120_000
_SINGLE_TURN_HEAD_CHARS = 4_000
_SINGLE_TURN_TAIL_CHARS = 8_000

ROLE_LABELS = {
    "system": "System",
    "developer": "System",
    "user": "User",
    "assistant": "Assistant",
    "tool": "Tool Result",
}


@dataclass(frozen=True)
class TextAttachment:
    """Plain-text file attached alongside the chat prompt for long-context overflow."""

    filename: str
    text: str


@dataclass
class FlatPrompt:
    text: str
    images: list[str] = field(default_factory=list[str])
    """Image references (data URLs or http(s) URLs) found in the messages, in order."""
    attachments: list[TextAttachment] = field(default_factory=list[TextAttachment])
    """Overflow plain-text attachments (e.g. ``conversation_history.txt``)."""

    @property
    def total_chars(self) -> int:
        return len(self.text) + sum(len(att.text) for att in self.attachments)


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

    Never skips ``tool`` turns: appended tool outputs must reach the model, so
    their presence forces the full prompt rather than a bare user follow-up.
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


AGENT_ROLE_LABELS = {
    "user": "User",
    "assistant": "Agent",
}


def _format_turn(role: str, text: str, *, agent_mode: bool) -> str:
    if agent_mode:
        # Tool turns already carry their function name in "[Tool Output (name)]".
        return text if role == "tool" else f"[{AGENT_ROLE_LABELS.get(role, role.title())}]\n{text}"
    label = ROLE_LABELS.get(role, role.title())
    return f"[{label}]\n{text}"


def _render_agent_step(system: list[str], turns: list[tuple[str, str]],
                       tool_section: str, tool_choice: Any = None,
                       overflow_note: str = "") -> str:
    """Third-person prompt for requests with tools (see ``AGENT_STEP_PREAMBLE``).

    The client's system prompt ("You are X ...") is quoted as the agent's
    instructions instead of being addressed to muse.ai, whose own persona
    rejects it."""
    blocks = [AGENT_STEP_PREAMBLE]
    if system:
        blocks.append("[Agent instructions]\n" + "\n\n".join(system))
    blocks.append(tool_section)
    conversation = [_format_turn(role, text, agent_mode=True) for role, text in turns]
    if overflow_note:
        conversation.insert(0, overflow_note)
    blocks.append("[Conversation the program is handling]\n\n" + "\n\n".join(conversation))
    blocks.append(agent_step_instructions(tool_choice))
    return "\n\n".join(blocks)


def _render_blocks(turns: list[tuple[str, str]], overflow_note: str = "") -> list[str]:
    """Render the full multi-turn prompt block list (requests without tools)."""
    blocks: list[str] = []
    if overflow_note:
        blocks.append(overflow_note)
    for role, text in turns:
        blocks.append(_format_turn(role, text, agent_mode=False))

    blocks.append(
        "[Instruction]\n"
        "Continue the conversation above and reply as the Assistant to the last User message. "
        "Output only the reply.",
    )
    return blocks


def _preview_of(text: str, filename: str) -> str:
    head = text[:_SINGLE_TURN_HEAD_CHARS]
    tail = text[-_SINGLE_TURN_TAIL_CHARS:]
    omitted = max(0, len(text) - len(head) - len(tail))
    return (
        f"[Content offloaded to attached file `{filename}` ({len(text):,} chars). "
        f"Inspect `{filename}` for the full text.]\n\n"
        f"--- START PREVIEW ---\n{head}\n"
        f"--- ... ({omitted:,} chars omitted; see {filename}) ... ---\n"
        f"{tail}\n--- END PREVIEW ---"
    )


def _build_overflow_note(
    older: list[tuple[str, str]],
    archived_chars: int,
    attachments: list[TextAttachment],
    *,
    agent_mode: bool,
) -> str:
    if older:
        kb = archived_chars / 1024.0
        if agent_mode:
            return (
                f"[Earlier Conversation Attached: conversation_history.txt "
                f"({len(older)} earlier turns, ~{kb:.0f} KB)]\n"
                "Older conversation history was attached as `conversation_history.txt` because the "
                "full transcript exceeds the chat input box. You MAY inspect the attached "
                "`conversation_history.txt` (head/tail/search) whenever you need earlier facts, "
                "paths, decisions, or tool results — while still outputting ONLY the fenced "
                "```json tool-call block for any action on the user's external environment "
                "(or a direct final answer)."
            )
        return (
            f"[Earlier Conversation Attached: conversation_history.txt "
            f"({len(older)} earlier turns, ~{kb:.0f} KB)]\n"
            "The earlier turns of this conversation are in the attached "
            "`conversation_history.txt` file. Inspect `conversation_history.txt` whenever you "
            "need context from earlier turns."
        )
    if attachments and agent_mode:
        names = ", ".join(f"`{att.filename}`" for att in attachments)
        return (
            f"[Full Context Attached: {names}]\n"
            f"You MAY inspect {names} to read the full text before choosing the next "
            "external-agent step (fenced ```json tool-call block or final plain-text answer)."
        )
    return ""


def _apply_overflow(
    system: list[str],
    rest: list[tuple[str, str]],
    tool_section: str,
    tool_choice: Any,
    full_rendered: str,
    *,
    threshold: int,
    keep_recent_budget: int,
) -> tuple[str, list[TextAttachment]]:
    """Offload older history (or an oversized final turn) to ``.txt`` attachments."""
    if threshold <= 0 or len(full_rendered) <= threshold or not rest:
        return full_rendered, []

    keep_recent = min(keep_recent_budget, max(1, threshold // 2))
    overhead = sum(len(s) for s in system) + len(tool_section)
    if overhead + keep_recent > threshold:
        keep_recent = max(0, threshold - overhead)

    agent_mode = bool(tool_section)
    attachments: list[TextAttachment] = []
    per_turn_cap = max(1, keep_recent)

    # Always keep the newest turn inline (or a head+tail preview if that turn
    # itself exceeds the inline budget, e.g. a 500 KB tool output or single log).
    last_role, last_text = rest[-1]
    if len(last_text) > per_turn_cap and len(last_text) > _SINGLE_TURN_HEAD_CHARS + _SINGLE_TURN_TAIL_CHARS:
        fname = "prompt_context.txt" if len(rest) == 1 else "latest_turn.txt"
        attachments.append(TextAttachment(filename=fname, text=last_text))
        last_inline = (last_role, _preview_of(last_text, fname))
    else:
        last_inline = (last_role, last_text)

    # Walk backwards from the penultimate turn, keeping recent normal turns
    # inline up to `keep_recent` so the triggering user prompt and recent tool
    # calls stay visible inline even when the final turn was oversized.
    split_idx = len(rest) - 1
    kept_chars = len(last_inline[1])
    while split_idx > 0:
        cand_len = len(rest[split_idx - 1][1])
        if cand_len > per_turn_cap or kept_chars + cand_len > keep_recent:
            break
        split_idx -= 1
        kept_chars += cand_len

    older = rest[:split_idx]
    recent = [*rest[split_idx:-1], last_inline]

    archived_chars = 0
    if older:
        archived_body = "\n\n".join(
            _format_turn(role, text, agent_mode=agent_mode) for role, text in older
        )
        archived_chars = len(archived_body)
        attachments.insert(0, TextAttachment(filename="conversation_history.txt", text=archived_body))

    if not attachments:
        return full_rendered, []

    overflow_note = _build_overflow_note(older, archived_chars, attachments, agent_mode=agent_mode)
    if agent_mode:
        inline = _render_agent_step(
            system, recent, tool_section, tool_choice, overflow_note=overflow_note,
        )
    else:
        instructions = (
            "<system_instructions>\n" + "\n\n".join(system) + "\n</system_instructions>"
            if system
            else ""
        )
        body = "\n\n".join(_render_blocks(recent, overflow_note=overflow_note))
        inline = f"{instructions}\n\n{body}" if instructions else body

    log.info(
        "long-context overflow: %d chars -> inline=%d chars + %d attachment(s) (%d chars total)",
        len(full_rendered),
        len(inline),
        len(attachments),
        sum(len(att.text) for att in attachments),
    )
    return inline, attachments


def flatten_messages(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    *,
    overflow_threshold_chars: int = DEFAULT_OVERFLOW_THRESHOLD_CHARS,
    overflow_keep_recent_chars: int = DEFAULT_OVERFLOW_KEEP_RECENT_CHARS,
) -> FlatPrompt:
    images: list[str] = []
    turns: list[tuple[str, str]] = []
    for msg in messages:
        role = msg.get("role", "user")
        text = _message_to_text(msg, images).strip()
        if text:
            turns.append((role, text))

    if not turns:
        return FlatPrompt(text="", images=images)

    tool_section = format_tools_prompt(tools) if tools else ""
    system = [text for role, text in turns if role in ("system", "developer")]
    rest = [(role, text) for role, text in turns if role not in ("system", "developer")]

    if tool_section:
        rendered = _render_agent_step(system, rest, tool_section, tool_choice)
        inline, attachments = _apply_overflow(
            system, rest, tool_section, tool_choice, rendered,
            threshold=overflow_threshold_chars,
            keep_recent_budget=overflow_keep_recent_chars,
        )
        return FlatPrompt(text=inline, images=images, attachments=attachments)

    # The muse web chat has no system role, so system/developer messages are
    # folded, in order, into a delimited block that leads the prompt; buried
    # mid-transcript as "[System]" turns they were ignored by the model.
    instructions = ""
    if system:
        instructions = "<system_instructions>\n" + "\n\n".join(system) + "\n</system_instructions>"

    if not rest:
        return FlatPrompt(text=instructions, images=images)

    if _is_verbatim_single_turn(rest, tool_section):
        body = rest[0][1]
    else:
        body = "\n\n".join(_render_blocks(rest))
    rendered = f"{instructions}\n\n{body}" if instructions else body
    inline, attachments = _apply_overflow(
        system, rest, "", None, rendered,
        threshold=overflow_threshold_chars,
        keep_recent_budget=overflow_keep_recent_chars,
    )
    return FlatPrompt(text=inline, images=images, attachments=attachments)
