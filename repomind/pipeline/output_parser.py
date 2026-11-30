"""Bounded extraction of one JSON document from noisy tool output."""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class JSONParseStatus(StrEnum):
    SUCCESS = "SUCCESS"
    JSON_MISSING = "JSON_MISSING"
    JSON_MALFORMED = "JSON_MALFORMED"
    MULTIPLE_DOCUMENTS = "MULTIPLE_DOCUMENTS"
    UNEXPECTED_TYPE = "UNEXPECTED_TYPE"
    SCHEMA_INVALID = "SCHEMA_INVALID"
    INVALID_UTF8 = "INVALID_UTF8"
    INPUT_TOO_LARGE = "INPUT_TOO_LARGE"


@dataclass(frozen=True)
class JSONExtractionResult:
    """Structured parse outcome; source bytes remain owned by the caller."""

    parsed_payload: Any | None
    parser_status: JSONParseStatus
    source_artifact: str | None = None
    document_start: int | None = None
    document_end: int | None = None
    diagnostics: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def succeeded(self) -> bool:
        return self.parser_status == JSONParseStatus.SUCCESS


def _matching_container_end(text: str, start: int) -> int | None:
    """Find an exact object/array boundary while respecting JSON strings and escapes."""
    if start >= len(text) or text[start] not in "[{":
        return None
    matching = {"{": "}", "[": "]"}
    stack = [matching[text[start]]]
    in_string = False
    escaped = False
    for index in range(start + 1, len(text)):
        character = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue
        if character == '"':
            in_string = True
        elif character in matching:
            stack.append(matching[character])
        elif character in "}]":
            if not stack or stack[-1] != character:
                return index + 1
            stack.pop()
            if not stack:
                return index + 1
    return None


def _looks_like_json_start(text: str, start: int) -> bool:
    """Ignore progress decorations such as ``[==== 20%]`` and prose braces."""
    cursor = start + 1
    while cursor < len(text) and text[cursor].isspace():
        cursor += 1
    if cursor >= len(text):
        return True  # incomplete candidate at end of output
    character = text[cursor]
    if text[start] == "{":
        return character in {'"', "}"}
    return character in {'"', "{", "[", "]", "t", "f", "n", "-"} or character.isdigit()


def _reject_nonstandard_constant(value: str) -> None:
    raise ValueError(f"Non-standard JSON constant {value!r}")


def extract_json_document(
    raw: bytes | str,
    *,
    source_artifact: str | None = None,
    expected_type: type[Any] | tuple[type[Any], ...] | None = None,
    max_bytes: int = 8 * 1024 * 1024,
) -> JSONExtractionResult:
    """Extract exactly one valid object/array, rejecting ambiguous or damaged output.

    Candidate boundaries are found with a string/escape-aware bracket scanner and
    each complete candidate is independently decoded by the standard JSON parser.
    Nested structures inside a valid document are not counted as extra documents.
    """
    if max_bytes < 1:
        raise ValueError("max_bytes must be positive")
    if isinstance(raw, bytes):
        if len(raw) > max_bytes:
            return JSONExtractionResult(
                None,
                JSONParseStatus.INPUT_TOO_LARGE,
                source_artifact,
                errors=(f"Input exceeds the {max_bytes}-byte parser limit",),
            )
        try:
            text = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            return JSONExtractionResult(
                None,
                JSONParseStatus.INVALID_UTF8,
                source_artifact,
                diagnostics=(f"Invalid UTF-8 at byte offset {exc.start}",),
                errors=("Tool output is not valid UTF-8",),
            )
    elif isinstance(raw, str):
        try:
            raw_size = len(raw.encode("utf-8", errors="strict"))
        except UnicodeEncodeError as exc:
            return JSONExtractionResult(
                None,
                JSONParseStatus.INVALID_UTF8,
                source_artifact,
                diagnostics=(f"Invalid Unicode surrogate at character offset {exc.start}",),
                errors=("Tool output cannot be encoded as valid UTF-8",),
            )
        if raw_size > max_bytes:
            return JSONExtractionResult(
                None,
                JSONParseStatus.INPUT_TOO_LARGE,
                source_artifact,
                errors=(f"Input exceeds the {max_bytes}-byte parser limit",),
            )
        text = raw
    else:
        raise TypeError("raw must be bytes or str")

    candidates: list[tuple[Any, int, int]] = []
    malformed: list[tuple[int, int | None, str]] = []
    index = 0
    decoder = json.JSONDecoder(parse_constant=_reject_nonstandard_constant)
    while index < len(text):
        if text[index] not in "[{" or not _looks_like_json_start(text, index):
            index += 1
            continue
        start = index
        end = _matching_container_end(text, start)
        if end is None:
            malformed.append((start, None, "Unterminated JSON object or array"))
            # The remainder is nested under this unmatched candidate; do not salvage
            # an object/array fragment from inside possibly truncated JSON.
            break
        candidate_text = text[start:end]
        try:
            value = decoder.decode(candidate_text)
        except (json.JSONDecodeError, ValueError) as exc:
            malformed.append((start, end, str(exc)))
            # Do not salvage a valid-looking nested object from a malformed document.
            index = end
            continue
        candidates.append((value, start, end))
        index = end

    diagnostics = tuple(
        f"JSON candidate at character {start} is malformed"
        for start, _end, _reason in malformed
    )
    if len(candidates) > 1:
        spans = ", ".join(f"{start}:{end}" for _value, start, end in candidates)
        return JSONExtractionResult(
            None,
            JSONParseStatus.MULTIPLE_DOCUMENTS,
            source_artifact,
            diagnostics=diagnostics + (f"Found multiple JSON documents at {spans}",),
            errors=("Tool output contains more than one JSON document",),
        )
    if not candidates:
        if malformed:
            return JSONExtractionResult(
                None,
                JSONParseStatus.JSON_MALFORMED,
                source_artifact,
                diagnostics=diagnostics,
                errors=("No valid JSON object or array could be decoded",),
            )
        return JSONExtractionResult(
            None,
            JSONParseStatus.JSON_MISSING,
            source_artifact,
            errors=("Tool output contains no JSON object or array",),
        )

    value, start, end = candidates[0]
    malformed_after_document = any(
        malformed_start > start for malformed_start, _end, _reason in malformed
    )
    if malformed_after_document:
        return JSONExtractionResult(
            None,
            JSONParseStatus.JSON_MALFORMED,
            source_artifact,
            start,
            end,
            diagnostics=diagnostics,
            errors=("Tool output also contains an incomplete or malformed JSON candidate",),
        )
    if expected_type is not None and not isinstance(value, expected_type):
        expected_name = (
            ", ".join(item.__name__ for item in expected_type)
            if isinstance(expected_type, tuple)
            else expected_type.__name__
        )
        return JSONExtractionResult(
            None,
            JSONParseStatus.UNEXPECTED_TYPE,
            source_artifact,
            start,
            end,
            errors=(f"Expected JSON {expected_name}; got {type(value).__name__}",),
        )

    warning_list: list[str] = []
    if text[:start].strip() or text[end:].strip():
        warning_list.append("Non-JSON text was present outside the extracted document")
    if malformed:
        warning_list.append("Malformed brace-like text preceded the extracted document")
    return JSONExtractionResult(
        value,
        JSONParseStatus.SUCCESS,
        source_artifact,
        start,
        end,
        diagnostics=diagnostics,
        warnings=tuple(warning_list),
    )
