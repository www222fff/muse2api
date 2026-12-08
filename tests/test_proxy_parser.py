"""Paste-a-proxy-list parser: formats, redaction and the duplicate/limit rules."""

from __future__ import annotations

from muse2api.imports.proxy_parser import (
    FORMAT_JSON,
    FORMAT_LINE,
    FORMAT_MIXED,
    FORMAT_URL,
    parse_proxy_document,
)


def test_bare_host_port_uses_the_default_protocol():
    result = parse_proxy_document("1.1.1.1:1080\nproxy.example.com:8080")
    assert [d.url for d in result.items] == [
        "http://1.1.1.1:1080", "http://proxy.example.com:8080"]
    assert result.format == FORMAT_LINE
    assert result.issues == []


def test_host_port_user_pass_column_format():
    result = parse_proxy_document("2.2.2.2:7890:alice:s3cret")
    (draft,) = result.items
    assert (draft.host, draft.port, draft.username, draft.password) == (
        "2.2.2.2", 7890, "alice", "s3cret")
    assert draft.url == "http://alice:s3cret@2.2.2.2:7890"


def test_user_pass_at_host_port():
    result = parse_proxy_document("bob:p@ss@3.3.3.3:1080")
    (draft,) = result.items
    assert draft.username == "bob"
    assert draft.password == "p@ss"
    assert draft.host == "3.3.3.3"


def test_url_forms_and_percent_encoding():
    result = parse_proxy_document(
        "socks5h://u%40x:p%2Fss@4.4.4.4:1080\nhttps://5.5.5.5:443\nsocks://6.6.6.6:1081")
    assert [d.protocol for d in result.items] == ["socks5h", "https", "socks5"]
    first = result.items[0]
    assert first.username == "u@x"
    assert first.password == "p/ss"
    assert first.url == "socks5h://u%40x:p%2Fss@4.4.4.4:1080"
    assert result.format == FORMAT_URL


def test_trailing_comment_becomes_the_name():
    result = parse_proxy_document("7.7.7.7:1080 # 住宅-美国-01")
    assert result.items[0].name == "住宅-美国-01"


def test_comments_and_blank_lines_are_skipped():
    result = parse_proxy_document("# header\n\n  // note\n8.8.8.8:1080\n")
    assert len(result.items) == 1
    assert result.items[0].line == 4


def test_bad_lines_become_redacted_issues():
    result = parse_proxy_document("9.9.9.9:1080\nnonsense\n10.0.0.1:70000\nuser:secret@")
    assert len(result.items) == 1
    reasons = [issue.reason for issue in result.issues]
    assert any("unrecognised" in reason for reason in reasons)
    assert any("out of range" in reason for reason in reasons)
    assert any("missing host" in reason or "unrecognised" in reason for reason in reasons)
    assert result.issues[0].line == 2
    # No password survives into an issue, even one that failed to parse.
    joined = " ".join(issue.raw for issue in result.issues)
    assert "secret" not in joined


def test_duplicates_are_reported_once():
    result = parse_proxy_document("1.1.1.1:1080\n1.1.1.1:1080\n1.1.1.1:1080")
    assert len(result.items) == 1
    assert [issue.line for issue in result.issues] == [2, 3]
    assert all("duplicate" in issue.reason for issue in result.issues)


def test_mixed_document_is_labelled_mixed():
    result = parse_proxy_document("1.1.1.1:1080\nsocks5://u:p@2.2.2.2:1080")
    assert result.format == FORMAT_MIXED
    assert len(result.items) == 2


def test_line_limit_stops_and_reports():
    text = "\n".join(f"10.0.{i // 250}.{i % 250}:1080" for i in range(6))
    result = parse_proxy_document(text, max_items=4)
    assert len(result.items) == 4
    assert result.issues[-1].line == 0
    assert "4-line limit" in result.issues[-1].reason


def test_json_array_of_objects():
    text = """[
      {"host": "1.0.0.1", "port": 1080, "username": "u", "password": "p",
       "protocol": "socks5", "name": "香港"},
      {"ip": "1.0.0.2", "port": "8080"}
    ]"""
    result = parse_proxy_document(text)
    assert result.format == FORMAT_JSON
    assert [(d.host, d.port, d.protocol) for d in result.items] == [
        ("1.0.0.1", 1080, "socks5"), ("1.0.0.2", 8080, "http")]
    assert result.items[0].name == "香港"


def test_json_array_of_strings_and_bad_entries():
    result = parse_proxy_document('["1.1.1.1:1080", {"port": 1}, 42]')
    assert [d.url for d in result.items] == ["http://1.1.1.1:1080"]
    assert len(result.issues) == 2


def test_invalid_json_is_one_issue():
    result = parse_proxy_document("[{\"host\": ")
    assert result.items == []
    assert result.format == FORMAT_JSON
    assert "invalid JSON" in result.issues[0].reason


def test_empty_document():
    result = parse_proxy_document("   \n\n")
    assert result.items == []
    assert result.issues == []
