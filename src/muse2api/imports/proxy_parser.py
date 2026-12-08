"""Parse a pasted proxy list into :class:`ProxyDraft` values.

Supported line formats (one proxy per line, ``#`` starts a trailing name comment)::

    host:port
    host:port:username:password
    username:password@host:port
    scheme://host:port
    scheme://username:password@host:port

``scheme`` is one of http / https / socks5 / socks5h and defaults to http. The whole
document may also be a JSON array of objects (``host``/``port``/``username``/``password``/
``protocol``/``name``) or a JSON array of strings in any format above, which is what most
export tools produce.

The parser is pure: no network, no store, no logging of secrets. Unparsable lines become
:class:`ImportIssue` entries with a redacted copy of the text, so the admin preview can
show "line 7: unrecognised proxy line" without leaking a password.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .types import (
    ImportIssue,
    ProxyDraft,
    ProxyParseResult,
    normalize_protocol,
    redact_line,
    split_proxy_url,
)

FORMAT_LINE = "host:port[:user:pass]"
FORMAT_URL = "scheme://[user:pass@]host:port"
FORMAT_MIXED = "mixed"
FORMAT_JSON = "json"

_HOST_RE = re.compile(r"^[A-Za-z0-9._\-\[\]:]+$")


def _numbered(prefix: str, index: int) -> str:
    return f"{prefix}-{index:02d}" if prefix else ""


def _redact_proxy_line(line: str) -> str:
    """Keep the shape of a proxy line but never its credentials."""
    text = line.strip()
    if "://" in text:
        return redact_line(text)
    if "@" in text:
        endpoint = text.rpartition("@")[2]
        return f"***@***{endpoint}" if endpoint else "***"
    parts = text.split(":")
    if len(parts) == 4:
        return f"{parts[0]}:{parts[1]}:***:***"
    return redact_line(text)


def parse_proxy_document(
    text: str,
    *,
    max_items: int = 500,
    default_protocol: str = "http",
    name_prefix: str = "",
) -> ProxyParseResult:
    """Parse ``text`` into drafts, one per usable line, in input order.

    ``name_prefix`` fills a display name (``prefix-01``, ``prefix-02``, ...) on entries
    that carry none, so imported proxies stay distinguishable in the dashboard.
    """
    stripped = (text or "").strip()
    if not stripped:
        return ProxyParseResult(format=FORMAT_LINE)
    if stripped[0] in "[{":
        return _parse_json(
            stripped,
            max_items=max_items,
            default_protocol=default_protocol,
            name_prefix=name_prefix,
        )
    return _parse_lines(
        stripped.splitlines(),
        max_items=max_items,
        default_protocol=default_protocol,
        name_prefix=name_prefix,
    )


def _parse_lines(
    lines: list[str],
    *,
    max_items: int,
    default_protocol: str,
    name_prefix: str = "",
) -> ProxyParseResult:
    items: list[ProxyDraft] = []
    issues: list[ImportIssue] = []
    formats: set[str] = set()
    seen: set[str] = set()
    overflow = False
    for lineno, raw in enumerate(lines, 1):
        line, _, name = raw.partition("#")
        line = line.strip()
        name = name.strip()
        if not line or line.startswith("//"):
            continue
        if len(items) >= max_items:
            overflow = True
            break
        try:
            draft, fmt = _parse_line(line, default_protocol)
        except ValueError as exc:
            issues.append(ImportIssue(line=lineno, raw=_redact_proxy_line(raw), reason=str(exc)))
            continue
        draft.line = lineno
        draft.name = name or draft.name or _numbered(name_prefix, len(items) + 1)
        if draft.dedupe_key in seen:
            issues.append(ImportIssue(
                line=lineno, raw=_redact_proxy_line(raw), reason="duplicate of an earlier line"))
            continue
        seen.add(draft.dedupe_key)
        formats.add(fmt)
        items.append(draft)
    if overflow:
        issues.append(ImportIssue(
            line=0, raw="",
            reason=f"stopped at the {max_items}-line limit; import the rest separately"))
    return ProxyParseResult(
        format=FORMAT_MIXED if len(formats) > 1 else (next(iter(formats)) if formats else FORMAT_LINE),
        items=items,
        issues=issues,
    )


def _parse_line(line: str, default_protocol: str) -> tuple[ProxyDraft, str]:
    """One proxy line -> (draft, format label). Raises ``ValueError`` when unusable."""
    if "://" in line:
        return split_proxy_url(line), FORMAT_URL
    if "@" in line:
        credentials, _, endpoint = line.rpartition("@")
        username, _, password = credentials.partition(":")
        draft = _draft_from_endpoint(endpoint, default_protocol)
        draft.username = username
        draft.password = password
        return draft, FORMAT_LINE
    parts = line.split(":")
    if len(parts) == 2:
        return _draft_from_endpoint(line, default_protocol), FORMAT_LINE
    if len(parts) == 4:
        host, port, username, password = parts
        draft = _draft_from_endpoint(f"{host}:{port}", default_protocol)
        draft.username = username
        draft.password = password
        return draft, FORMAT_LINE
    raise ValueError("unrecognised proxy line (expected host:port[,user:pass])")


def _draft_from_endpoint(endpoint: str, default_protocol: str) -> ProxyDraft:
    host, sep, port_text = endpoint.strip().rpartition(":")
    if not sep or not host:
        raise ValueError("missing host:port")
    if not _HOST_RE.match(host):
        raise ValueError("host contains characters a proxy line cannot carry")
    try:
        port = int(port_text)
    except ValueError as exc:
        raise ValueError("port is not a number") from exc
    if not 0 < port < 65536:
        raise ValueError("port out of range")
    return ProxyDraft(host=host, port=port, protocol=normalize_protocol(default_protocol))


def _parse_json(
    text: str,
    *,
    max_items: int,
    default_protocol: str,
    name_prefix: str = "",
) -> ProxyParseResult:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return ProxyParseResult(
            format=FORMAT_JSON,
            issues=[ImportIssue(line=exc.lineno, raw="", reason=f"invalid JSON: {exc.msg}")],
        )
    if isinstance(data, dict):
        data = data.get("proxies") or data.get("data") or [data]
    if not isinstance(data, list):
        return ProxyParseResult(
            format=FORMAT_JSON,
            issues=[ImportIssue(line=0, raw="", reason="JSON must be an array of proxies")],
        )

    items: list[ProxyDraft] = []
    issues: list[ImportIssue] = []
    seen: set[str] = set()
    for index, entry in enumerate(data, 1):
        if len(items) >= max_items:
            issues.append(ImportIssue(
                line=0, raw="",
                reason=f"stopped at the {max_items}-item limit; import the rest separately"))
            break
        try:
            draft = (
                _json_string(entry, default_protocol)
                if isinstance(entry, str)
                else _json_object(entry, default_protocol)
            )
        except ValueError as exc:
            issues.append(ImportIssue(line=index, raw=redact_line(str(entry)), reason=str(exc)))
            continue
        draft.line = index
        draft.name = draft.name or _numbered(name_prefix, len(items) + 1)
        if draft.dedupe_key in seen:
            issues.append(ImportIssue(
                line=index, raw=redact_line(str(entry)), reason="duplicate of an earlier item"))
            continue
        seen.add(draft.dedupe_key)
        items.append(draft)
    return ProxyParseResult(format=FORMAT_JSON, items=items, issues=issues)


def _json_string(entry: str, default_protocol: str) -> ProxyDraft:
    return _parse_line(entry.strip(), default_protocol)[0]


def _json_object(entry: Any, default_protocol: str) -> ProxyDraft:
    if not isinstance(entry, dict):
        raise ValueError("expected an object or a string")
    host = str(entry.get("host") or entry.get("ip") or entry.get("addr") or "").strip()
    port_text = entry.get("port") or entry.get("proxy_port") or ""
    if not host:
        raise ValueError("missing host")
    try:
        port = int(str(port_text).strip())
    except ValueError as exc:
        raise ValueError("missing or invalid port") from exc
    if not 0 < port < 65536:
        raise ValueError("port out of range")
    protocol = str(
        entry.get("protocol") or entry.get("scheme") or entry.get("type") or default_protocol
    )
    return ProxyDraft(
        host=host,
        port=port,
        protocol=normalize_protocol(protocol),
        username=str(entry.get("username") or entry.get("user") or entry.get("login") or ""),
        password=str(entry.get("password") or entry.get("pass") or entry.get("pwd") or ""),
        name=str(entry.get("name") or entry.get("remark") or entry.get("title") or ""),
    )
