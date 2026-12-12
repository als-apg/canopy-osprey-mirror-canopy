"""The renderer's channel walk: which strings in a node's props it subscribes to.

A port of the rule in the runtime's ``collectPVs`` (``canopy-screen-runtime``
``packages/runtime/src/render/collectPVs.ts``): every string under a prop key
that full-matches :data:`CHANNEL_KEY`, at any depth, except under
:data:`SKIPPED_PROPS`; nothing for a node the renderer does not mount as a
widget (an ``embedded-display``, an ``unknown-widget`` or a type outside
:data:`MAPPED_TYPES`). :func:`written_channels` is the part of it a control
writes. The screen walk, the semantic check and the lint's PV
pass read it from here, so they agree on what a node subscribes to. The channel
prefixes, action types and write-capable types every walk and check compares
against are defined here too, once.

Stdlib only; imports nothing from ``canopy_mcp``.
"""

from __future__ import annotations

import re
from typing import Any
from collections.abc import Iterator

Path = tuple[str | int, ...]

#: The IR types the renderer maps onto a widget (its ``TYPE_MAP``), sorted;
#: ``absolute-canvas`` and ``embedded-display`` are drawn by the renderer itself
#: and not listed. A test asserts this equals the vectors' ``mappedTypes``.
MAPPED_TYPES: tuple[str, ...] = (
    "arc",
    "ellipse",
    "frame",
    "group",
    "group-box",
    "image-view",
    "line",
    "polygon",
    "pv-array-plot",
    "pv-button",
    "pv-byte-led",
    "pv-checkbox",
    "pv-enum-combobox",
    "pv-gauge",
    "pv-label",
    "pv-led",
    "pv-meter",
    "pv-multi-state-led",
    "pv-progress-bar",
    "pv-radio-group",
    "pv-scrollbar",
    "pv-slider",
    "pv-spinbox",
    "pv-tabs",
    "pv-tank",
    "pv-text-input",
    "pv-thermometer",
    "pv-toggle",
    "qwidget-container",
    "rectangle",
    "regular-button",
    "related-display-button",
    "scroll-area",
    "shell-command-button",
    "strip-chart",
    "tabs",
    "text-label",
    "waveform-plot",
    "xy-plot",
)
_MAPPED = frozenset(MAPPED_TYPES)

EMBED_TYPE = "embedded-display"
UNKNOWN_TYPE = "unknown-widget"
# Channel-name prefixes: a formula, and a local (in-browser) variable.
FORMULA_PREFIX = "formula://"
LOC_PREFIX = "loc://"
# Action types: a PV write, and opening another screen.
WRITE_PV_ACTION = "write_pv"
OPEN_DISPLAY_ACTION = "open_display"
#: Control types that write their PV channels. Without a write relay on the
#: server they render but write nothing.
WRITE_CAPABLE_TYPES: frozenset[str] = frozenset(
    {
        "pv-button",
        "pv-toggle",
        "pv-slider",
        "pv-text-input",
        "pv-checkbox",
        "pv-enum-combobox",
        "pv-spinbox",
        "pv-radio-group",
        "pv-scrollbar",
    }
)
#: Channel keys a write-capable widget only reads, at any depth: a button shows
#: its state, alarm border and disconnected look from ``readbackPV``, and a click
#: never writes it.
READ_ONLY_CHANNEL_KEYS = frozenset({"readbackPV"})
_RENDERER_NATIVE_TYPES = frozenset({"absolute-canvas", EMBED_TYPE})

# Prop keys that name a PV channel, at any depth (JS `^(...)$`, so fullmatch).
CHANNEL_KEY = re.compile(r"pv|pvName|channel|[A-Za-z0-9]+_channels?|[a-z][A-Za-z0-9]*(?:Channel|PV)")
# Props never read for channels: actions write, rules are read separately, an embed's
# macros are values for the child, not PVs of this screen, and the channels of a hover
# label are subscribed only while the label shows (:func:`hover_channels`).
SKIPPED_PROPS = frozenset({"actions", "macros", "rules", "hoverLabelLines"})


def is_unmapped(ntype: Any) -> bool:
    """Whether the renderer draws ``ntype`` as no widget (an ``unknown-widget`` or a type it does not map)."""
    if not isinstance(ntype, str):
        return True
    return ntype == UNKNOWN_TYPE or (ntype not in _MAPPED and ntype not in _RENDERER_NATIVE_TYPES)


def mounts_children(ntype: Any) -> bool:
    """Whether the renderer mounts the children of a node of type ``ntype``."""
    return ntype != EMBED_TYPE and not is_unmapped(ntype)


def iter_channels(ntype: Any, props: Any) -> Iterator[tuple[Path, str]]:
    """``(path under props, string)`` for every channel a node's props name, in document order.

    A list adds its index to the path and keeps its key. Nothing for an embed,
    an unmapped type or ``props`` that is not a dict.
    """
    if ntype == EMBED_TYPE or is_unmapped(ntype) or not isinstance(props, dict):
        return
    for key, value in props.items():
        if key not in SKIPPED_PROPS:
            yield from _walk(value, key, (key,))


def written_channels(ntype: Any, props: Any) -> Iterator[tuple[Path, str]]:
    """``(path under props, string)`` for every channel a node can write, in document order.

    A write-capable widget writes each of its channels (:func:`iter_channels`) but
    those under a key of :data:`READ_ONLY_CHANNEL_KEYS`. Nothing for any other type.
    """
    if not isinstance(ntype, str) or ntype not in WRITE_CAPABLE_TYPES:
        return
    for path, name in iter_channels(ntype, props):
        if not any(isinstance(step, str) and step in READ_ONLY_CHANNEL_KEYS for step in path):
            yield path, name


def hover_channels(props: Any) -> Iterator[tuple[Path, str]]:
    """``(path under props, string)`` for every channel a node's hover label reads, in order.

    The runtime's ``hoverLabelLines``: each entry of the ``hoverLabelLines`` list that is an
    object with a non-blank string ``pv``. Not a channel the node shows: the label reads it
    only while it shows.
    """
    lines = props.get("hoverLabelLines") if isinstance(props, dict) else None
    for i, line in enumerate(lines if isinstance(lines, list) else []):
        pv = line.get("pv") if isinstance(line, dict) else None
        if isinstance(pv, str) and pv.strip():
            yield ("hoverLabelLines", i, "pv"), pv


def _walk(value: Any, key: str, path: Path) -> Iterator[tuple[Path, str]]:
    if isinstance(value, str):
        if CHANNEL_KEY.fullmatch(key):
            yield path, value
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from _walk(item, key, (*path, i))
    elif isinstance(value, dict):
        for k, v in value.items():
            if k not in SKIPPED_PROPS:
                yield from _walk(v, k, (*path, k))
