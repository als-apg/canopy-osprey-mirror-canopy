"""The screen record's JSON Schema, shipped as package data, and a check of one record against it.

A screen record is what one open screen showed at one moment: its widgets, their channels and values, the active
tab pages, and the writes sent since the screen was opened or last reloaded itself (``canopy-screen-record``,
version 1). The viewer builds it; canopy reads it back for the screenshot and hub tools.

``data/screen-record.schema.json`` is a byte copy of canopy-screen-runtime's
``packages/runtime/src/record/screen-record.schema.json``, the single definition of the record. Never edit the
copy by hand: re-copy it. The viewer's ``apps/viewer/scripts/check-fixture-copies.mjs`` compares the two files,
and ``tests/canopy_mcp/test_screen_record.py`` does too when ``CANOPY_SCHEMA_SIBLINGS`` names the runtime
checkout.

Standard library and ``jsonschema`` only, so both the MCP server core and the shared screen library can use it.
"""

from __future__ import annotations

import json
from typing import Any
from pathlib import Path
from functools import lru_cache

from jsonschema import Draft202012Validator

__all__ = ["SCHEMA_PATH", "load_schema", "record_errors", "validator"]

DATA_DIR = Path(__file__).resolve().parent / "data"

#: The screen record JSON Schema, a byte copy of canopy-screen-runtime's
#: ``packages/runtime/src/record/screen-record.schema.json``.
SCHEMA_PATH = DATA_DIR / "screen-record.schema.json"


@lru_cache(maxsize=1)
def load_schema() -> dict[str, Any]:
    """The parsed screen record schema."""
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def validator() -> Draft202012Validator:
    """A draft 2020-12 validator for the screen record schema, built once."""
    return Draft202012Validator(load_schema())


def record_errors(record: Any) -> list[str]:
    """Every way ``record`` breaks the schema, as ``"<path>: <message>"``; empty when it is a valid record."""
    errors = sorted(validator().iter_errors(record), key=lambda error: list(error.absolute_path))
    return [f"{error.json_path}: {error.message}" for error in errors]
