"""The packaged screen record schema is a valid JSON Schema and accepts full screen and tool records.

``canopy_mcp/data/screen-record.schema.json`` is a byte copy of canopy-screen-runtime's
``packages/runtime/src/record/screen-record.schema.json``, and ``fixtures/tool-records`` holds byte copies of the
example tool records beside it. These tests fail when the schema is not valid draft 2020-12, when it refuses the
sample screen record below (every widget and channel shape the record has) or an example tool record, or when it
accepts records it exists to refuse. When ``CANOPY_SCHEMA_SIBLINGS`` names the runtime checkout, all copies are also
compared byte for byte with their originals; without it those tests are skipped.
"""

import os
import copy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from canopy_mcp.screen_record import SCHEMA_PATH, validator, load_schema, record_errors

SIBLINGS_ENV = "CANOPY_SCHEMA_SIBLINGS"
ORIGINAL = "packages/runtime/src/record/screen-record.schema.json"
ORIGINAL_TOOL_RECORDS = "packages/runtime/src/record/fixtures"

TOOL_RECORDS_DIR = Path(__file__).resolve().parent / "fixtures" / "tool-records"
TOOL_RECORDS = ("correlation", "trace", "waveform", "waveform-from-record")

RECORD = {
    "format": "canopy-screen-record",
    "version": 1,
    "origin": "window",
    "status": "drawn",
    "valueSource": "live",
    "target": {"label": "Production", "binding": "prod"},
    "screen": {
        "category": "library",
        "id": "sr/rf-overview",
        "rev": "3f2a9c1",
        "title": "RF overview",
        "macros": {"SECTOR": "01"},
        "source": {"type": "bob-converter", "sourceFile": "sr/rf_overview.bob"},
    },
    "openedAt": "2026-12-21T16:00:00.000Z",
    "capturedAt": "2026-12-21T16:05:12.345Z",
    "view": {"tabs": {"#tabs": 1}},
    "widgets": [
        {"key": "#tabs", "nodeId": "tabs", "type": "pv-tabs", "parent": None, "channels": []},
        {
            "key": "#freq",
            "nodeId": "freq",
            "type": "pv-text-input",
            "parent": "#tabs",
            "rules": [{"prop": "visible", "arm": None}],
            "channels": [
                {
                    "prop": "pv",
                    "name": "SR01:RF:FREQ:SP",
                    "local": False,
                    "write": "setpoint",
                    "connected": True,
                    "kind": "scalar",
                    "raw": 499.642,
                    "display": "499.642 MHz",
                    "opened": 499.64,
                    "units": "MHz",
                    "severity": "NO_ALARM",
                    "limits": {"low": 499, "high": 500},
                }
            ],
        },
        {
            "key": "#mode",
            "nodeId": "mode",
            "type": "pv-enum-combobox",
            "parent": "#tabs",
            "channels": [
                {
                    "prop": "pv",
                    "name": "SR01:RF:MODE",
                    "local": False,
                    "write": "setpoint",
                    "connected": True,
                    "kind": "enum",
                    "raw": 2,
                    "display": "Tracking",
                    "opened": 1,
                }
            ],
        },
        {
            "key": "#trip",
            "nodeId": "trip",
            "type": "pv-button",
            "parent": None,
            "channels": [
                {
                    "prop": "pv",
                    "name": "SR01:RF:STAT",
                    "local": False,
                    "write": "command",
                    "bit": 3,
                    "connected": True,
                    "kind": "scalar",
                    "raw": "NaN",
                    "display": "NaN",
                    "opened": "Infinity",
                }
            ],
        },
        {
            "key": "#note",
            "nodeId": "note",
            "type": "pv-label",
            "parent": None,
            "channels": [
                {
                    "prop": "pv",
                    "name": "loc://note",
                    "local": True,
                    "write": None,
                    "connected": True,
                    "kind": "string",
                    "raw": "conditioning",
                    "display": "conditioning",
                    "opened": "",
                }
            ],
        },
        {
            "key": "#cav",
            "nodeId": "cav",
            "type": "embedded-screen",
            "parent": None,
            "screenRef": "sr/rf-cavity",
            "channels": [],
        },
        {
            "key": "/5:cav#volts",
            "nodeId": "volts",
            "type": "pv-waveform-plot",
            "parent": "#cav",
            "channels": [
                {
                    "prop": "pv",
                    "name": "SR01:RF:CAV1:WF",
                    "local": False,
                    "write": None,
                    "connected": True,
                    "kind": "waveform",
                    "shape": [1024],
                },
                {
                    "prop": "xPv",
                    "name": "SR01:RF:CAV1:IMG",
                    "local": False,
                    "write": None,
                    "connected": True,
                    "kind": "image",
                    "shape": [480, 640],
                },
                {
                    "prop": "statusPv",
                    "name": "SR01:RF:CAV1:OFF",
                    "local": False,
                    "write": None,
                    "connected": False,
                    "kind": "scalar",
                },
                {
                    "prop": "labelPv",
                    "name": "SR01:RF:CAV1:NEW",
                    "local": False,
                    "write": None,
                    "connected": None,
                    "kind": None,
                },
            ],
        },
    ],
    "writes": [
        {
            "at": "2026-12-21T16:02:00.000Z",
            "channel": "SR01:RF:FREQ:SP",
            "old": 499.64,
            "new": 499.642,
            "outcome": "confirmed",
        },
        {
            "at": "2026-12-21T16:03:00Z",
            "channel": "SR01:RF:STAT",
            "old": None,
            "new": 8,
            "outcome": "unconfirmed",
            "via": "restore:entry-42",
        },
        {
            "at": "2026-12-21T16:04:00.000Z",
            "channel": "SR01:RF:TABLE:SP",
            "array": {
                "length": 500,
                "changed": [{"index": 3, "old": 1.5, "new": 2.5}, {"index": 7, "old": None, "new": "NaN"}],
                "more": 0,
            },
            "outcome": "confirmed",
        },
    ],
    "truncated": None,
}


def test_packaged_schema_is_valid_draft_2020_12() -> None:
    schema = load_schema()
    assert SCHEMA_PATH.is_file()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["$id"] == "urn:canopy:screen-record:1"
    Draft202012Validator.check_schema(schema)


def test_schema_accepts_the_sample_record() -> None:
    assert record_errors(RECORD) == []
    assert validator().is_valid(RECORD)


def test_schema_accepts_a_truncated_record() -> None:
    record = copy.deepcopy(RECORD)
    record["truncated"] = {"maxBytes": 4096, "stages": [1, 3], "droppedWidgets": 2, "droppedWrites": 0}
    assert record_errors(record) == []


def _without(field: str) -> dict:
    record = copy.deepcopy(RECORD)
    del record[field]
    return record


def _changed(path: tuple, value: object) -> dict:
    record = copy.deepcopy(RECORD)
    target = record
    for step in path[:-1]:
        target = target[step]
    target[path[-1]] = value
    return record


@pytest.mark.parametrize(
    "record",
    [
        pytest.param(_without("widgets"), id="missing-widgets"),
        pytest.param(_changed(("format",), "canopy-screen"), id="wrong-format"),
        pytest.param(_changed(("version",), 2), id="wrong-version"),
        pytest.param(_changed(("extra",), True), id="unknown-field"),
        pytest.param(_changed(("widgets", 1, "key"), "freq"), id="key-without-hash"),
        pytest.param(_changed(("widgets", 6, "channels", 2, "raw"), 1), id="raw-on-disconnected-channel"),
        pytest.param(
            _changed(("truncated",), {"maxBytes": 0, "stages": [], "droppedWidgets": 0, "droppedWrites": 0}),
            id="empty-truncation",
        ),
        pytest.param(_changed(("writes", 0, "new"), [1, 2]), id="array-in-new"),
        pytest.param(_changed(("writes", 0, "old"), [1, 2]), id="array-in-old"),
        pytest.param(_changed(("writes", 2, "new"), 1), id="array-write-with-new"),
        pytest.param(_changed(("writes", 2, "old"), None), id="array-write-with-old"),
        pytest.param(
            _changed(("writes", 2, "array", "changed"), [{"index": i, "old": 0, "new": 1} for i in range(17)]),
            id="too-many-changed-elements",
        ),
        pytest.param([], id="not-an-object"),
    ],
)
def test_schema_refuses_a_broken_record(record: object) -> None:
    errors = record_errors(record)
    assert errors
    assert all(isinstance(error, str) and ": " in error for error in errors)


@pytest.mark.parametrize(
    ("key", "valid"),
    [
        ("/0:cav#volts", True),
        ("/-:cav#volts", True),
        ("/hover:cav#volts", True),
        ("/0:cav/hover:lamp#volts", True),
        ("/hover:cav/-:detail#volts", True),
        ("/popup:cav#volts", False),
        ("/0:cav/popup:lamp#volts", False),
        ("/hovers:cav#volts", False),
        ("/:cav#volts", False),
    ],
)
def test_a_widget_key_names_how_each_nested_screen_is_drawn(key: str, valid: bool) -> None:
    assert (record_errors(_changed(("widgets", 6, "key"), key)) == []) is valid
    assert (record_errors(_changed(("widgets", 6, "parent"), key)) == []) is valid
    assert (record_errors(_changed(("view", "tabs"), {key: 1})) == []) is valid


def _tool_record(name: str) -> dict:
    return json.loads((TOOL_RECORDS_DIR / f"{name}.json").read_text(encoding="utf-8"))


def test_every_tool_record_fixture_is_checked() -> None:
    assert {path.name for path in TOOL_RECORDS_DIR.iterdir()} == {f"{name}.json" for name in TOOL_RECORDS}


@pytest.mark.parametrize("name", TOOL_RECORDS)
def test_schema_accepts_the_example_tool_records(name: str) -> None:
    record = _tool_record(name)
    assert record["kind"] == "tool"
    assert record_errors(record) == []


@pytest.mark.parametrize("field", ["kind", "tool", "curves", "columns"])
def test_schema_refuses_a_tool_record_without_a_field(field: str) -> None:
    record = _tool_record("waveform")
    del record[field]
    assert record_errors(record)


@pytest.mark.parametrize("field", ["screen", "widgets", "writes"])
def test_schema_refuses_a_tool_record_with_a_screen_field(field: str) -> None:
    assert record_errors({**_tool_record("waveform"), field: RECORD[field]})


@pytest.mark.parametrize("field", ["tool", "curves", "columns"])
def test_schema_refuses_a_screen_record_with_a_tool_field(field: str) -> None:
    assert record_errors({**RECORD, field: _tool_record("waveform")[field]})


def _sibling_originals(relative: str) -> list[Path]:
    """``relative`` in every sibling checkout that has it; skips the test when no sibling is named."""
    raw = os.environ.get(SIBLINGS_ENV, "").strip()
    if not raw:
        pytest.skip(f"{SIBLINGS_ENV} not set; sibling checkouts unavailable")
    roots = [Path(part) for part in raw.split(os.pathsep) if part.strip()]
    originals = [root / relative for root in roots if (root / relative).exists()]
    assert originals, f"no {relative} under any root in {SIBLINGS_ENV}={roots}"
    return originals


def test_packaged_schema_is_a_byte_copy_of_the_runtime_original() -> None:
    for original in _sibling_originals(ORIGINAL):
        assert original.read_bytes() == SCHEMA_PATH.read_bytes(), f"the packaged schema differs from {original}"


def test_tool_records_are_byte_copies_of_the_runtime_examples() -> None:
    copies = {path.name: path.read_bytes() for path in TOOL_RECORDS_DIR.iterdir()}
    for original in _sibling_originals(ORIGINAL_TOOL_RECORDS):
        examples = {path.name: path.read_bytes() for path in original.iterdir()}
        assert copies.keys() == examples.keys(), f"the example tool records differ from {original}"
        for name, content in examples.items():
            assert copies[name] == content, f"{name} differs from {original / name}"
