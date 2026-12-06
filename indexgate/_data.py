"""Shared validation and stable serialization for release inputs."""

import hashlib
import json
from pathlib import Path
from typing import Any


class IndexGateError(Exception):
    """A public, classifiable IndexGate operation error."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def text_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def validate_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise IndexGateError("invalid_input", f"{label} must be a nonblank string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise IndexGateError("invalid_input", f"{label} must be valid UTF-8") from error
    return value


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict:
    record = {}
    for key, value in pairs:
        if key in record:
            raise ValueError("duplicate JSON key")
        record[key] = value
    return record


def read_records(path: Path, label: str, fields: set[str]) -> list[dict]:
    by_id = {}
    try:
        with Path(path).open(encoding="utf-8") as source:
            for number, line in enumerate(source, 1):
                try:
                    record = json.loads(line, object_pairs_hook=_unique_keys)
                except (ValueError, RecursionError) as error:
                    raise IndexGateError(
                        "invalid_input", f"{label} line {number} is invalid JSON"
                    ) from error
                if not isinstance(record, dict) or record.keys() != fields:
                    raise IndexGateError(
                        "invalid_input", f"{label} line {number} has invalid fields"
                    )
                identifier = validate_text(record["id"], f"{label} ID on line {number}")
                if identifier in by_id:
                    raise IndexGateError(
                        "invalid_input", f"{label} line {number} has a duplicate ID"
                    )
                by_id[identifier] = record
    except (OSError, UnicodeDecodeError) as error:
        raise IndexGateError(
            "invalid_input", f"{label} must be a readable UTF-8 JSONL file"
        ) from error
    if not by_id:
        raise IndexGateError("invalid_input", f"{label} must contain at least one record")
    return [by_id[identifier] for identifier in sorted(by_id)]
