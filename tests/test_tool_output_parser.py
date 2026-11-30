from __future__ import annotations

import json

import pytest

from repomind.pipeline.output_parser import (
    JSONParseStatus,
    extract_json_document,
)


def test_extracts_clean_json_object_and_array() -> None:
    obj = extract_json_document(b'{"ok":true}', expected_type=dict)
    array = extract_json_document('[{"ok":true}]', expected_type=list)

    assert obj.parser_status == JSONParseStatus.SUCCESS
    assert obj.parsed_payload == {"ok": True}
    assert array.parser_status == JSONParseStatus.SUCCESS
    assert array.parsed_payload == [{"ok": True}]


@pytest.mark.parametrize(
    "prefix",
    [
        "Working... ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━ 100% 0:00:01\n",
        "Bandit security scan completed. JSON follows:\n",
    ],
)
def test_extracts_bandit_json_after_progress_or_text(prefix: str) -> None:
    payload = {
        "errors": [],
        "results": [
            {
                "code": "B105",
                "filename": "src/auth.py",
                "issue_confidence": "HIGH",
                "issue_severity": "MEDIUM",
                "issue_text": "Possible hardcoded password",
                "line_number": 17,
                "test_id": "B105",
                "test_name": "hardcoded_password_string",
            }
        ],
        "metrics": {"_totals": {"CONFIDENCE.HIGH": 1, "SEVERITY.MEDIUM": 1}},
    }
    raw = (prefix + json.dumps(payload) + "\nScan finished successfully.").encode()

    result = extract_json_document(raw, expected_type=dict)

    assert result.parser_status == JSONParseStatus.SUCCESS
    assert result.parsed_payload == payload
    assert result.document_start == len(prefix)
    assert result.document_end == len(prefix) + len(json.dumps(payload))
    assert result.warnings


def test_extracts_nested_objects_and_ignores_braces_inside_strings() -> None:
    payload = {
        "outer": {"inner": [1, {"text": "brace } and open {"}]},
        "escaped": 'quote: " slash: \\ newline: \n',
    }
    result = extract_json_document("prefix " + json.dumps(payload) + " suffix")

    assert result.parser_status == JSONParseStatus.SUCCESS
    assert result.parsed_payload == payload


def test_ignores_progress_brackets_and_prose_braces_before_json() -> None:
    result = extract_json_document("Progress [===== 75%] phase {working}\n{\"ready\": true}")
    assert result.parser_status == JSONParseStatus.SUCCESS
    assert result.parsed_payload == {"ready": True}
    assert result.warnings


def test_malformed_json_is_not_salvaged_from_a_nested_object() -> None:
    result = extract_json_document('{"outer": {"valid": true,}, "bad": 1}')

    assert result.parser_status == JSONParseStatus.JSON_MALFORMED
    assert result.parsed_payload is None


@pytest.mark.parametrize("raw", ["ordinary tool output", "Working... 100%\nno data"])
def test_reports_missing_json(raw: str) -> None:
    result = extract_json_document(raw)
    assert result.parser_status == JSONParseStatus.JSON_MISSING
    assert result.errors


def test_reports_multiple_documents_even_with_text_between() -> None:
    result = extract_json_document('progress {"first": 1}\nthen [2, 3] done')

    assert result.parser_status == JSONParseStatus.MULTIPLE_DOCUMENTS
    assert result.parsed_payload is None
    assert result.document_start is None


def test_extracts_large_json_within_configured_limit() -> None:
    value = "x" * (2 * 1024 * 1024)
    result = extract_json_document(json.dumps({"large": value}), expected_type=dict)

    assert result.parser_status == JSONParseStatus.SUCCESS
    assert len(result.parsed_payload["large"]) == len(value)


def test_rejects_damaged_utf8_without_replacement_decoding() -> None:
    result = extract_json_document(b'{"text":"\xff"}')
    assert result.parser_status == JSONParseStatus.INVALID_UTF8
    assert "Invalid UTF-8" in result.diagnostics[0]


def test_rejects_wrong_top_level_json_type() -> None:
    result = extract_json_document("[]", expected_type=dict)
    assert result.parser_status == JSONParseStatus.UNEXPECTED_TYPE
    assert result.errors


def test_rejects_oversized_input_before_scanning() -> None:
    result = extract_json_document(b'{"x":1}', max_bytes=4)
    assert result.parser_status == JSONParseStatus.INPUT_TOO_LARGE
