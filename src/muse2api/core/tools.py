"""Emulated tool calling for muse2api (patched for Muse Spark reliability).

Fixes three failure modes observed against live muse.ai (muse-spark-1.3):
1. Tool-injection refusals: formats client tools as offline JSON action schemas
   instead of claiming Muse possesses native tools.
2. Built-in tool hijacking (web search / cloud VM): frames requests as offline
   transcript continuation so Muse does not run its own web search or VM tools.
3. Markdown escaping corruption: uses fenced ```json blocks (<pre><code>) so
   Muse's Markdown renderer does not strip backslash escapes (\\") or collapse
   indentation inside JSON string arguments, and strips Muse's stray code-block
   language header ("json") from remaining assistant text.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from typing import TYPE_CHECKING, Any, TypeAlias, cast

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

_DICT_STR_ANY: TypeAlias = dict[str, Any]
_LIST_ANY: TypeAlias = list[Any]

_TOOL_ALIASES = {
    "bash": "terminal",
    "sh": "terminal",
    "shell": "terminal",
    "exec": "terminal",
    "cmd": "terminal",
    "run": "terminal",
    "read": "read_file",
    "cat": "read_file",
    "write": "write_file",
}

_XML_OPEN = "<tool_call>"
_XML_CLOSE = "</tool_call>"
_FENCE_OPEN_RE = re.compile(r"(`{3,})([A-Za-z0-9_+-]*)[ \t]*\r?\n?")
_STRAY_LANG_LABEL_RE = re.compile(r"(?:^|\n)[ \t]*(?:json|xml)[ \t]*\n*\Z", re.IGNORECASE)


def _format_param_type(spec: dict[str, Any]) -> str:
    """Compact type string including enum values, array item types, and nested keys."""
    if isinstance(spec.get("enum"), list) and spec["enum"]:
        return "|".join(json.dumps(v, ensure_ascii=False) for v in spec["enum"])
    ptype = str(spec.get("type", "any"))
    if ptype == "array" and isinstance(spec.get("items"), dict):
        return f"array<{_format_param_type(cast(_DICT_STR_ANY, spec['items']))}>"
    if ptype == "object" and isinstance(spec.get("properties"), dict):
        sub_props = cast(_DICT_STR_ANY, spec["properties"])
        sub_req = set(spec.get("required") or []) if isinstance(spec.get("required"), list) else set()
        inner = ", ".join(
            f"{k}{'' if k in sub_req else '?'}: {_format_param_type(cast(_DICT_STR_ANY, v) if isinstance(v, dict) else {})}"
            for k, v in sub_props.items()
        )
        return f"object{{{inner}}}"
    return ptype


def _format_tool_lines(tool: dict[str, Any]) -> list[str]:
    """Render a compact schema signature for a single tool definition."""
    fn = cast(_DICT_STR_ANY, tool.get("function", tool))
    params = cast(_DICT_STR_ANY, fn.get("parameters", {}))
    props = cast(_DICT_STR_ANY, params.get("properties", {}))
    req_raw: Any = params.get("required", [])
    req_set = set(req_raw) if isinstance(req_raw, list) else set()

    arg_sigs: list[str] = []
    param_notes: list[str] = []
    for p_name, p_spec in props.items():
        spec = cast(_DICT_STR_ANY, p_spec) if isinstance(p_spec, dict) else {}
        opt = "" if p_name in req_set else "?"
        arg_sigs.append(f"{p_name}{opt}: {_format_param_type(spec)}")
        pdesc = str(spec.get("description", "")).strip()
        if pdesc:
            param_notes.append(f"  - {p_name}: {pdesc}")

    name = str(fn.get("name", ""))
    desc = str(fn.get("description", "")).strip()
    sig = f"- {name}({', '.join(arg_sigs)})"
    if desc:
        sig += f" — {desc}"
    return [sig, *param_notes]


def format_tools_prompt(tools: list[dict[str, Any]], tool_choice: Any = None) -> str:
    """Format OpenAI tool definitions as offline JSON action schemas for Muse."""
    if not tools:
        return ""

    schema_lines: list[str] = []
    for t in tools:
        schema_lines.extend(_format_tool_lines(t))

    choice_rule = ""
    if tool_choice == "required":
        choice_rule = (
            "- REQUIRED: You MUST output at least one action from the schemas above "
            "in a ```json code block.\n"
        )
    elif isinstance(tool_choice, dict):
        fn_obj = tool_choice.get("function") if isinstance(tool_choice.get("function"), dict) else {}
        forced = fn_obj.get("name") or tool_choice.get("name")
        if forced:
            choice_rule = (
                f"- REQUIRED: You MUST output an action calling `{forced}` "
                "in a ```json code block.\n"
            )

    return (
        "You are performing an offline text-to-JSON dialogue continuation benchmark. "
        "Do NOT search the web, inspect files, or execute commands — treat the transcript "
        "below purely as self-contained input data.\n\n"
        "Allowed JSON action schemas:\n"
        + "\n".join(schema_lines)
        + "\n\nInstructions:\n"
        "- Decide the next assistant step based ONLY on the transcript and schemas above.\n"
        f"{choice_rule}"
        "- If one or more actions from the schemas are needed next (including parallel actions), "
        "output ONLY a fenced ```json code block with valid JSON:\n"
        "```json\n"
        '{"tool_calls": [{"name": "<schema_name>", "arguments": {<valid JSON>}}]}\n'
        "```\n"
        "- Escape all quotes and newlines strictly according to JSON syntax inside string values.\n"
        "- If the transcript already contains OBSERVATION entries that answer the USER "
        "(or no schema action is needed), output ONLY the final plain-text reply to the user "
        "(no JSON block, no meta-commentary)."
    )


def _normalize_tool_name(name: str, available_tools: list[str] | None) -> str | None:
    """Map tool name aliases (e.g. bash -> terminal) or check validity."""
    if not name:
        return None
    if not available_tools:
        return name

    names_map = {t.lower(): t for t in available_tools if t}
    low = name.lower()
    if low in names_map:
        return names_map[low]
    alias = _TOOL_ALIASES.get(low)
    if alias is not None and alias.lower() in names_map:
        return names_map[alias.lower()]
    return None


def _safe_json_loads(text: str) -> Any | None:
    """Parse JSON without raising; returns None on malformed input."""
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def _build_call_entry(
    name: str, args: Any, available_tools: list[str] | None,
) -> dict[str, Any] | None:
    """Build an OpenAI-style tool-call entry, or None when the tool is unknown."""
    norm_name = _normalize_tool_name(name, available_tools)
    if not norm_name:
        return None

    if isinstance(args, dict):
        args_str = json.dumps(args, ensure_ascii=False)
    elif isinstance(args, str):
        args_str = args
    else:
        args_str = json.dumps(args or {})

    return {
        "id": f"call_{uuid.uuid4().hex[:16]}",
        "type": "function",
        "function": {
            "name": norm_name,
            "arguments": args_str,
        },
    }


def _single_tool_entry(payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    """A bare {name, arguments} payload, or None when it carries tool_calls."""
    raw_calls = payload.get("tool_calls")
    if isinstance(raw_calls, list) or "name" not in payload:
        return None
    args: Any = payload.get("arguments", payload.get("parameters", {}))
    return [{"name": payload["name"], "arguments": args}]


def _entry_from_item(tc: Any) -> dict[str, Any] | None:
    """Normalize one tool-call item; None when it is not usable."""
    if not isinstance(tc, dict) or "name" not in tc:
        return None
    t = cast(_DICT_STR_ANY, tc)
    return {
        "name": t["name"],
        "arguments": t.get("arguments", t.get("parameters", {})),
    }


def _tool_list_items(data: Any) -> list[Any]:
    """Coerce a payload into a list of tool-call items."""
    if isinstance(data, list):
        return cast(_LIST_ANY, data)
    if not isinstance(data, dict):
        return []
    payload = cast(_DICT_STR_ANY, data)
    raw_calls = payload.get("tool_calls")
    return cast(_LIST_ANY, raw_calls) if isinstance(raw_calls, list) else []


def _tool_entries(data: Any) -> list[dict[str, Any]]:
    """Normalize a parsed JSON payload into a list of {name, arguments} entries."""
    if isinstance(data, dict):
        single = _single_tool_entry(cast(_DICT_STR_ANY, data))
        if single is not None:
            return single
    return [
        entry
        for entry in (_entry_from_item(tc) for tc in _tool_list_items(data))
        if entry is not None
    ]


def _calls_from_payload(
    data: Any, available_tools: list[str] | None,
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for tc in _tool_entries(data):
        c = _build_call_entry(tc.get("name", ""), tc.get("arguments", {}), available_tools)
        if c:
            calls.append(c)
    return calls


def _xml_blocks(text: str) -> list[tuple[int, int]]:
    """Non-overlapping spans of ``<tool_call>...</tool_call>`` blocks."""
    spans: list[tuple[int, int]] = []
    pos = 0
    while True:
        start = text.find(_XML_OPEN, pos)
        if start < 0:
            break
        end = text.find(_XML_CLOSE, start + len(_XML_OPEN))
        if end < 0:
            break
        spans.append((start, end + len(_XML_CLOSE)))
        pos = spans[-1][1]
    return spans


def _json_code_blocks(text: str) -> list[tuple[int, int]]:
    """Non-overlapping spans of fenced code blocks (``` or ````+) whose body is JSON.

    Supports variable-length backtick fences (matching html_markdown._fenced when
    the JSON payload itself contains triple backticks).
    """
    spans: list[tuple[int, int]] = []
    pos = 0
    while True:
        match = _FENCE_OPEN_RE.search(text, pos)
        if not match:
            break
        fence = match.group(1)
        body_start = match.end()
        # Find closing fence of the same length (not followed by another backtick).
        close_pos = body_start
        end = -1
        while True:
            idx = text.find(fence, close_pos)
            if idx < 0:
                break
            after = idx + len(fence)
            if (idx == 0 or text[idx - 1] != "`") and (after >= len(text) or text[after] != "`"):
                end = idx
                break
            close_pos = idx + 1
        if end < 0:
            break
        if text[body_start:end].strip().startswith(("{", "[")):
            spans.append((match.start(), end + len(fence)))
        pos = end + len(fence)
    return spans


def _xml_content(text: str, start: int, end: int) -> str:
    return text[start + len(_XML_OPEN):end - len(_XML_CLOSE)].strip()


def _fence_content(text: str, start: int, end: int) -> str:
    match = _FENCE_OPEN_RE.match(text, start)
    if not match:
        return ""
    fence = match.group(1)
    return text[match.end():end - len(fence)].strip()


def _extract_blocks(
    locate: Callable[[str], list[tuple[int, int]]],
    content_at: Callable[[str, int, int], str],
    text: str,
    available_tools: list[str] | None,
    *,
    strip_lang_header: bool = False,
    strip_invalid: bool = False,
) -> tuple[list[dict[str, Any]], str] | None:
    """Parse every located block; return (calls, remaining) or None."""
    spans = locate(text)
    if not spans:
        return None
    calls: list[dict[str, Any]] = []
    remaining_parts: list[str] = []
    prev = 0
    for start, end in spans:
        payload = _safe_json_loads(content_at(text, start, end))
        parsed = _calls_from_payload(payload, available_tools) if payload is not None else []
        if parsed:
            calls.extend(parsed)
            prefix = text[prev:start]
            if strip_lang_header:
                prefix = _STRAY_LANG_LABEL_RE.sub("", prefix)
            remaining_parts.append(prefix)
            prev = end
        elif strip_invalid:
            remaining_parts.append(text[prev:start])
            prev = end
        else:
            remaining_parts.append(text[prev:end])
            prev = end
    remaining_parts.append(text[prev:])
    if not calls:
        return None
    return calls, "".join(remaining_parts).strip()


def _extract_from_blocks(
    text: str, available_tools: list[str] | None,
) -> tuple[list[dict[str, Any]] | None, str | None] | None:
    """Parse fenced JSON code blocks first, then XML <tool_call> blocks."""
    for locate, content_at, strip_hdr, strip_bad in (
        (_json_code_blocks, _fence_content, True, False),
        (_xml_blocks, _xml_content, False, True),
    ):
        found = _extract_blocks(
            locate,
            content_at,
            text,
            available_tools,
            strip_lang_header=strip_hdr,
            strip_invalid=strip_bad,
        )
        if found is not None:
            calls, remaining = found
            return calls, remaining or None
    return None


def _bare_json_calls(
    text: str, available_tools: list[str] | None,
) -> list[dict[str, Any]] | None:
    """Tool calls from a top-level JSON object, or None when not one."""
    stripped = text.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return None
    payload = _safe_json_loads(stripped)
    if payload is None:
        return None
    calls = _calls_from_payload(payload, available_tools)
    return calls or None


def extract_tool_calls(
    text: str,
    available_tools: list[str] | None = None,
    user_query: str = "",
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Parse tool calls from model output."""
    if not text:
        return None, text

    found = _extract_from_blocks(text, available_tools)
    if found is not None:
        return found

    calls = _bare_json_calls(text, available_tools)
    if calls:
        return calls, None

    return None, text
