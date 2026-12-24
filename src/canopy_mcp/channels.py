"""The renderer's channel walk: which strings in a node's props it subscribes to.

A port of the rule in the runtime's ``collectPVs`` (``canopy-screen-runtime``
``packages/runtime/src/render/collectPVs.ts``): every string under a prop key
that full-matches :data:`CHANNEL_KEY`, at any depth, except under
:data:`SKIPPED_PROPS`; nothing for a node the renderer does not mount as a
widget (an ``embedded-display``, an ``unknown-widget`` or a type outside
:data:`MAPPED_TYPES`). The screen walk, the semantic check and the lint's PV
pass read it from here, so they agree on what a node subscribes to.

What a node can write is defined here too: :func:`written_channels` for a widget,
:func:`action_targets` for an action. So are the channel prefixes, action types
and write-capable types every walk and check compares against.

Stdlib only; imports nothing from ``canopy_mcp``.
"""

from __future__ import annotations

import re
from typing import Any, NamedTuple
from collections.abc import Callable, Iterator

Path = tuple[str | int, ...]

#: The IR types the renderer maps onto a widget (its ``TYPE_MAP``), sorted;
#: ``absolute-canvas`` and ``embedded-display`` are drawn by the renderer itself
#: and not listed. A test asserts this equals the vectors' ``mappedTypes``.
MAPPED_TYPES: tuple[str, ...] = (
    "analog-clock",
    "arc",
    "ellipse",
    "frame",
    "group",
    "group-box",
    "image-view",
    "line",
    "live-image",
    "macro-chooser",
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
    "pv-table",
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
    "waterfall-plot",
    "waveform-plot",
    "waveform-table",
    "xy-plot",
)
_MAPPED = frozenset(MAPPED_TYPES)

EMBED_TYPE = "embedded-display"
UNKNOWN_TYPE = "unknown-widget"
# Channel-name prefixes: a formula, and a local (in-browser) variable.
FORMULA_PREFIX = "formula://"
LOC_PREFIX = "loc://"
# Action types: a PV write, writing a saved set of values back, and opening another screen.
WRITE_PV_ACTION = "write_pv"
RESTORE_VALUES_ACTION = "restore_values"
OPEN_DISPLAY_ACTION = "open_display"
#: The action types that write to the machine, each with the key that names what it writes:
#: a channel, a list of channels, the staging scope whose values it writes, or the plan it
#: queues. The runtime's ``hasMachineWrite`` (``packages/runtime/src/render/nodeWrites.ts``);
#: a test compares them with a copy of its set and of the types its dispatcher runs.
WRITING_ACTIONS: dict[str, str] = {
    WRITE_PV_ACTION: "pvName",
    RESTORE_VALUES_ACTION: "pvs",
    "apply_staged": "scope",
    "queue_plan": "plan",
}
#: The writing actions that name their channels; the others name a scope or a plan.
CHANNEL_ACTIONS = frozenset({WRITE_PV_ACTION, RESTORE_VALUES_ACTION})
#: Control types that write their PV channels by their type alone. Without a write relay on the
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
        "pv-tabs",
    }
)


class PropsWriter(NamedTuple):
    """How a widget that writes only when its props say so names what it writes."""

    #: The prop that holds the written channels; its other channels are only read.
    written: str
    #: The props that decide whether it writes.
    switches: frozenset[str]
    #: Whether it writes with these props.
    writes: Callable[[dict[str, Any]], bool]


#: Widget types that write by their props, not their type (:func:`is_writer`): a waveform
#: table with ``editable: true`` writes its ``pv``; a live image with a ``roiWriteType`` other
#: than ``none``, outside its simple view, writes its ``roiWriteChannels``.
PROPS_WRITERS: dict[str, PropsWriter] = {
    "waveform-table": PropsWriter("pv", frozenset({"editable"}), lambda props: props.get("editable") is True),
    "live-image": PropsWriter(
        "roiWriteChannels",
        frozenset({"roiWriteType", "simpleView"}),
        lambda props: props.get("roiWriteType") not in (None, "none") and props.get("simpleView") is not True,
    ),
}
#: Channel keys a write-capable widget only reads, at any depth: a button shows
#: its state, alarm border and disconnected look from ``readbackPV``, and a click
#: never writes it.
READ_ONLY_CHANNEL_KEYS = frozenset({"readbackPV"})
_RENDERER_NATIVE_TYPES = frozenset({"absolute-canvas", EMBED_TYPE})

# Prop keys that name a PV channel, at any depth (JS `^(...)$`, so fullmatch).
CHANNEL_KEY = re.compile(r"pv|pvName|channels?|[A-Za-z0-9]+_channels?|[a-z][A-Za-z0-9]*(?:Channels?|PV)")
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


def is_writer(ntype: Any, props: Any, rules: Any = None) -> bool:
    """Whether a widget can write a PV by its type or its props (its actions are judged apart).

    A type of :data:`WRITE_CAPABLE_TYPES`, or one of :data:`PROPS_WRITERS` whose props make it
    write. A rule on one of the props that decide counts too: it can turn the writes on after
    the screen was reviewed.
    """
    if not isinstance(ntype, str):
        return False
    if ntype in WRITE_CAPABLE_TYPES:
        return True
    writer = PROPS_WRITERS.get(ntype)
    if writer is None:
        return False
    if any(isinstance(rule, dict) and _targets(rule, writer.switches) for rule in _list(rules)):
        return True
    return isinstance(props, dict) and writer.writes(props)


def written_channels(
    ntype: Any, props: Any, *, rules: Any = None, substituted: Any = None
) -> Iterator[tuple[Path, str]]:
    """``(path under props, string)`` for every channel a node can write, in document order.

    A write-capable widget writes each of its channels (:func:`iter_channels`) but
    those under a key of :data:`READ_ONLY_CHANNEL_KEYS`; a writer by its props only
    those under its :data:`PROPS_WRITERS` prop. Nothing for a node that is no
    :func:`is_writer`, which is judged with ``rules`` and on the ``substituted``
    props when they are given (a ``roiWriteType`` may be a macro).
    """
    if not is_writer(ntype, props if substituted is None else substituted, rules):
        return
    writer = PROPS_WRITERS.get(ntype)
    for path, name in iter_channels(ntype, props):
        if writer is not None and path[0] != writer.written:
            continue
        if not any(isinstance(step, str) and step in READ_ONLY_CHANNEL_KEYS for step in path):
            yield path, name


def action_targets(atype: Any, action: Any) -> Iterator[tuple[Path, str]]:
    """``(path under the action, string)`` for everything an action of type ``atype`` names to write.

    Channels for a type of :data:`CHANNEL_ACTIONS`, else the scope or the plan. Nothing for a
    type outside :data:`WRITING_ACTIONS`. ``atype`` is given apart: the action's own ``type``
    may be a macro.
    """
    key = WRITING_ACTIONS.get(atype) if isinstance(atype, str) else None
    if key is None or not isinstance(action, dict):
        return
    value = action.get(key)
    if atype == RESTORE_VALUES_ACTION:
        for i, name in enumerate(_list(value)):
            if isinstance(name, str):
                yield (key, i), name
    elif isinstance(value, str):
        yield (key,), value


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


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _targets(rule: dict[str, Any], names: frozenset[str]) -> bool:
    target = rule.get("targetProperty")
    return isinstance(target, str) and target.strip() in names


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
