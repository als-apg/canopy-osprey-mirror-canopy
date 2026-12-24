"""The channel walk: which strings in a node's props the renderer subscribes to."""

import ast
from pathlib import Path

import pytest

from canopy_mcp import channels
from canopy_mcp.channels import (
    EMBED_TYPE,
    UNKNOWN_TYPE,
    is_writer,
    iter_channels,
    written_channels,
)

SRC = Path(channels.__file__).parent


def _imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names.append(node.module or "")
    return names


def test_walk_yields_path_and_string_for_every_channel_key():
    props = {
        "pv": "A",
        "controlPV": "B",
        "limits": {"lowChannel": "C", "high": "not a channel"},
        "curves": [
            {"y_channels": ["D", 7, "E"], "y_channel": "F"},
            {"y_channels": "G", "x_channel": "H"},
        ],
        "text": "not a channel",
        "precision": 3,
    }
    assert list(iter_channels("pv-slider", props)) == [
        (("pv",), "A"),
        (("controlPV",), "B"),
        (("limits", "lowChannel"), "C"),
        (("curves", 0, "y_channels", 0), "D"),
        (("curves", 0, "y_channels", 2), "E"),
        (("curves", 0, "y_channel"), "F"),
        (("curves", 1, "y_channels"), "G"),
        (("curves", 1, "x_channel"), "H"),
    ]


def test_walk_skips_actions_macros_and_rules_at_any_depth():
    props = {
        "actions": [{"type": "write_pv", "pvName": "TOP:ACTION"}],
        "macros": {"pv": "TOP:MACRO"},
        "rules": [{"pvs": [{"channel": "TOP:RULE"}]}],
        "tabs": [
            {
                "pv": "KEPT",
                "actions": [{"pvName": "DEEP:ACTION"}],
                "macros": {"channel": "DEEP:MACRO"},
                "rules": {"pv": "DEEP:RULE"},
            }
        ],
    }
    assert list(iter_channels("pv-tabs", props)) == [(("tabs", 0, "pv"), "KEPT")]


@pytest.mark.parametrize("ntype", [EMBED_TYPE, UNKNOWN_TYPE, "edm-mystery", None, 3])
def test_walk_yields_nothing_for_embed_unknown_and_unmapped(ntype):
    assert list(iter_channels(ntype, {"pv": "A", "channel": "B"})) == []


@pytest.mark.parametrize("props", [None, "pv", ["pv"], 3])
def test_walk_yields_nothing_when_props_is_not_a_dict(props):
    assert list(iter_channels("pv-label", props)) == []


def test_absolute_canvas_mounts_children_and_names_no_mapped_type():
    assert channels.mounts_children("absolute-canvas")
    assert channels.mounts_children("group")
    assert not channels.mounts_children(EMBED_TYPE)
    assert not channels.mounts_children(UNKNOWN_TYPE)
    assert not channels.mounts_children("edm-mystery")
    assert channels.is_unmapped(UNKNOWN_TYPE) and not channels.is_unmapped(EMBED_TYPE)


def test_module_imports_no_reader():
    imported = _imported_modules(SRC / "channels.py")
    assert imported, "the module imports at least the standard library"
    assert not [name for name in imported if name.split(".")[0] == "canopy_mcp"]


def test_semantic_has_no_function_local_import_of_screens():
    tree = ast.parse((SRC / "check" / "semantic.py").read_text(encoding="utf-8"))
    local = [
        node.module
        for fn in ast.walk(tree)
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef)
        for node in ast.walk(fn)
        if isinstance(node, ast.ImportFrom)
    ]
    assert local == []
    assert "canopy_mcp.channels" in _imported_modules(SRC / "check" / "semantic.py")


def test_a_write_capable_widget_writes_every_channel_but_its_readbacks():
    props = {
        "pv": "W:CMD",
        "readbackPV": "R:STATE",
        "curves": [{"readbackPV": "R:DEEP", "channel": "W:DEEP"}],
        "hoverLabelLines": [{"pv": "R:HOVER"}],
    }
    assert list(written_channels("pv-button", props)) == [
        (("pv",), "W:CMD"),
        (("curves", 0, "channel"), "W:DEEP"),
    ]
    # the readbacks are still channels the widget subscribes to
    assert ("readbackPV",) in [path for path, _ in iter_channels("pv-button", props)]


@pytest.mark.parametrize("ntype", ["regular-button", "pv-label", "macro-chooser", EMBED_TYPE, UNKNOWN_TYPE, None])
def test_a_type_that_writes_no_channel_has_no_written_channels(ntype):
    assert list(written_channels(ntype, {"pv": "A", "readbackPV": "B"})) == []


def test_a_channels_list_names_one_channel_per_item():
    props = {"channels": ["A", "B"], "roiReadChannels": ["C", 7, "D"]}
    assert [name for _, name in iter_channels("live-image", props)] == ["A", "B", "C", "D"]


@pytest.mark.parametrize(
    ("ntype", "props", "writes"),
    [
        ("waveform-table", {"editable": True}, True),
        ("waveform-table", {"editable": False}, False),
        ("waveform-table", {"editable": "true"}, False),
        ("waveform-table", {}, False),
        ("live-image", {"roiWriteType": "xywh"}, True),
        ("live-image", {"roiWriteType": "none"}, False),
        ("live-image", {"roiWriteType": None}, False),
        ("live-image", {}, False),
        ("live-image", {"roiWriteType": "xywh", "simpleView": True}, False),
        ("live-image", {"roiWriteType": "xywh", "simpleView": False}, True),
        ("waterfall-plot", {"editable": True}, False),
        ("waveform-table", None, False),
        ("pv-tabs", {}, True),
        ("macro-chooser", {"pv": "A"}, False),
    ],
)
def test_a_widget_writes_by_its_type_or_its_props(ntype, props, writes):
    assert is_writer(ntype, props) is writes


@pytest.mark.parametrize(
    ("ntype", "target", "writes"),
    [
        ("waveform-table", "editable", True),
        ("live-image", "roiWriteType", True),
        ("live-image", "simpleView", True),
        ("live-image", "editable", False),
        ("waveform-table", "visible", False),
        ("waterfall-plot", "editable", False),
    ],
)
def test_a_rule_that_can_turn_the_writes_on_makes_a_writer(ntype, target, writes):
    assert is_writer(ntype, {}, [None, {"targetProperty": target}]) is writes


def test_an_editable_waveform_table_writes_only_its_pv():
    props = {"pv": "SR:WF", "editable": True, "labelsChannel": "SR:LABELS"}
    assert list(written_channels("waveform-table", props)) == [(("pv",), "SR:WF")]
    assert list(written_channels("waveform-table", {**props, "editable": False})) == []


def test_a_live_image_writes_only_its_region_of_interest():
    props = {
        "pv": "CAM:IMG",
        "roiReadChannels": ["R:X", "R:Y"],
        "roiWriteType": "${T}",
        "roiWriteChannels": ["W:X", "W:Y"],
    }
    assert [name for _, name in written_channels("live-image", props)] == ["W:X", "W:Y"]
    # the substituted props decide whether it writes
    assert list(written_channels("live-image", props, substituted={**props, "roiWriteType": "none"})) == []
