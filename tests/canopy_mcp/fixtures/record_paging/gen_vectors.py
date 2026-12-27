"""Write ``vectors.json``, the shared paging vectors of the screen record tools.

Run from the repository root after a change to the paging rule:
``uv run python tests/canopy_mcp/fixtures/record_paging/gen_vectors.py``. The replies
are this implementation's; ``tests/canopy_mcp/test_screen_record_tool.py`` checks the
rule's properties on them independently (the bound, exact reassembly).
"""

import json
import hashlib
from pathlib import Path

from fastmcp.exceptions import ToolError

from canopy_mcp.tools.screen_record import (
    PARTS_OF,
    CHUNK_TEXT_BYTES,
    COLUMN_ARG_BYTES,
    CHANNELS_ARG_BYTES,
    HEADER_WHOLE_BYTES,
    INLINE_RECORD_BYTES,
    page_reply,
    first_reply,
    record_parts,
)

OUT = Path(__file__).with_name("vectors.json")
CAPTURE = "0123456789abcdef0123456789abcdef"
SHOWN_UP_TO = 4096


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def channel(name, raw=5e-7, **extra):
    out = {"prop": "pv", "name": name, "local": name.startswith("loc://"), "write": None, "connected": True}
    out.update({"kind": "scalar", "raw": raw, "display": f"{raw} µA", "opened": raw, "units": "µA"})
    out.update(extra)
    return out


def widget(node, channels, parent=None):
    return {"key": f"#{node}", "nodeId": node, "type": "text-update", "parent": parent, "channels": channels}


def record(widgets, writes, source=None, title="Area °C"):
    return {
        "format": "canopy-screen-record",
        "version": 1,
        "origin": "headless",
        "status": "drawn",
        "valueSource": "mock",
        "target": None,
        "screen": {
            "category": "drafts",
            "id": "area/view",
            "rev": None,
            "title": title,
            "macros": {},
            "source": source,
        },
        "openedAt": "2026-12-21T10:00:00.000Z",
        "capturedAt": "2026-12-21T10:00:01.000Z",
        "view": {"tabs": {}},
        "widgets": widgets,
        "writes": writes,
        "truncated": None,
    }


def write(i):
    return {"at": "2026-12-21T10:00:00.500Z", "channel": f"SR:SP{i}", "old": None, "new": i, "outcome": "sent"}


def tool_channel(name, role="curve", connected=True, units="mm"):
    return {"name": name, "role": role, "connected": connected, "units": units}


def curve(cid, name, points, data, **extra):
    out = {"id": cid, "plot": 0, "role": "curve", "parent": None, "label": name, "channel": name, "xChannel": None}
    out.update({"expression": None, "inputs": None, "units": "mm", "archivedUntil": None})
    out["time"] = {"at": "2026-12-21T10:00:00.900Z"} if points else None
    out["counts"] = {"source": points or None, "drawn": points, "kept": points}
    out.update({"subtracted": False, "reference": None, "shift": 0, "look": {}, "recorded": None, "data": data})
    out.update(extra)
    return out


def tool_record(channels, curves, columns, note=""):
    settings = {"pvs": [c["name"] for c in channels if c["role"] == "curve"], "dec": 4096, "note": note}
    return {
        "format": "canopy-screen-record",
        "version": 1,
        "kind": "tool",
        "origin": "window",
        "valueSource": "live",
        "target": {"label": "Production", "binding": "prod"},
        "capturedAt": "2026-12-21T10:00:01.000Z",
        "tool": {"id": "waveform", "title": "Orbit °C", "settingsVersion": 1, "settings": settings},
        "mode": "live",
        "summary": ["X axis: element"],
        "channels": channels,
        "curves": curves,
        "columns": columns,
        "statistics": [{"curve": "x", "metric": "rms", "text": "0.5 µm", "value": 5e-7, "basis": "capture"}],
        "fits": [],
        "stripCharts": False,
        "truncated": None,
    }


def text(rec):
    # The viewer writes 5e-7 where Python writes 5e-07: keep the record text as a page would.
    return dump(rec).replace("5e-07", "5e-7")


QUOTED = 'say "µ" \\ end '
RECORDS = {
    "small": text(
        record(
            [
                widget("frame", []),
                widget("gauge", [channel("SR:BEAM:CURRENT")], parent="#frame"),
                widget("pair", [channel("SR:BEAM:CURRENT"), channel("loc://note", raw=1)]),
                widget("other", [channel("SR:RF:FREQ", raw=499.6)]),
            ],
            [write(0), write(1)],
        )
    ),
    "many": text(
        record(
            [widget(f"w{i}", [channel(f"SR:BPM{i % 60}:X", raw=i * 0.25)]) for i in range(150)],
            [write(i) for i in range(40)],
        )
    ),
    "oversized": text(
        record(
            [
                widget("w0", [channel("SR:A")]),
                widget("w1", [channel("SR:B", kind="string", raw="x", display=QUOTED * 2500)]),
                widget("w2", [channel("SR:" + "L" * 17000)]),
                widget("w3", [channel("SR:A")]),
            ],
            [],
        )
    ),
    "big-header": text(record([widget("w0", [channel("SR:A")])], [write(0)], source=QUOTED * 2000)),
    # A header just over HEADER_WHOLE_BYTES: a whole-header page would still fit the bound,
    # but the header is chunked in the first reply and under part header alike.
    "header-band": text(record([widget("w0", [channel("SR:A")])], [], source="s" * 15400)),
    # Widgets narrowed by channels span several pages, and one narrowed widget is chunked.
    "narrowed": text(
        record(
            [widget(f"w{i}", [channel("SR:A" if i % 2 == 0 else "SR:B", raw=i * 0.25)]) for i in range(120)]
            + [widget("big", [channel("SR:A", kind="string", raw="x", display="q" * 20000)])]
            + [widget(f"v{i}", [channel("SR:A" if i % 2 == 0 else "SR:B", raw=i)]) for i in range(4)],
            [],
        )
    ),
    # A tool's view: a channel in two roles, one that was disconnected, a curve without data,
    # and a column id that needs escaping.
    "tool": text(
        tool_record(
            [
                tool_channel("SR:BPM:X"),
                tool_channel("SR:BPM:Y", connected=False, units=None),
                tool_channel("SR:BPM:S", role="axis", units="m"),
                tool_channel("SR:BPM:X", role="trigger"),
            ],
            [
                curve("x", "SR:BPM:X", 4, {"i": "i", "x": "s", "y": 'x "µ"'}),
                curve("y", "SR:BPM:Y", 0, None, units=None),
            ],
            {"i": [0, 1, 2, 3], "s": [1.35, 4.92, 8.41, 13.07], 'x "µ"': [5e-7, None, -0.25, 12]},
        )
    ),
    # Channels and a column that span several pages, a channel and a curve that come in chunks.
    "tool-many": text(
        tool_record(
            [tool_channel(f"SR:BPM{i}:X", connected=i % 7 != 0) for i in range(300)]
            + [tool_channel("SR:" + "L" * 17000, role="input"), tool_channel("SR:RF:FREQ", role="input", units="Hz")],
            [
                curve("x", "SR:BPM0:X", 4000, {"i": "i", "y": "x.y"}),
                curve("sum", "Sum", 4000, {"i": "i", "y": "x.y"}, channel=None, expression=QUOTED * 1200, inputs={}),
                curve("z", "SR:BPM2:X", 0, None),
            ],
            {"i": list(range(4000)), "x.y": [None if i % 50 == 0 else i * 0.125 - 300 for i in range(4000)]},
        )
    ),
    # Settings too large for a whole header.
    "tool-big-header": text(
        tool_record(
            [tool_channel("SR:BPM:X")],
            [curve("x", "SR:BPM:X", 2, {"i": "i", "y": "y"})],
            {"i": [0, 1], "y": [0.5, 0.25]},
            note=QUOTED * 2000,
        )
    ),
}


def reply_fields(reply):
    data = reply.encode("utf-8")
    out = {"replyBytes": len(data), "replySha256": hashlib.sha256(data).hexdigest()}
    if len(data) <= SHOWN_UP_TO:
        out["reply"] = json.loads(reply)
    return out


def call(parts, args):
    args = dict(args)
    part = args.pop("part")
    return page_reply(CAPTURE, parts, part, **args)


def walk(name, parts):
    """The cases of a new capture of record ``name`` and of every page of its parts."""
    cases = []
    first = first_reply({"id": CAPTURE}, parts)
    cases.append({"name": f"{name}: new capture", "record": name, "args": None, **reply_fields(first)})
    starts = [{"part": part} for part in PARTS_OF[parts.kind] if part != "column"]
    starts += [{"part": "column", "column": column} for column in parts.columns]
    for args in starts:
        while args is not None:
            reply = call(parts, args)
            label = ", ".join(f"{k} {v}" for k, v in args.items())
            cases.append({"name": f"{name}: {label}", "record": name, "args": args, **reply_fields(reply)})
            args = json.loads(reply).get("next")
    return cases


def main():
    cases = []
    parts_of = {name: record_parts(rec) for name, rec in RECORDS.items()}
    for name, parts in parts_of.items():
        if parts.kind == "screen":
            cases += walk(name, parts)
    extra = [
        ("small", {"part": "widgets", "limit": 1}),
        ("small", {"part": "widgets", "offset": 2, "limit": 1}),
        ("small", {"part": "widgets", "channels": ["SR:BEAM:CURRENT"]}),
        ("small", {"part": "widgets", "channels": ["loc://note", "SR:RF:FREQ"]}),
        ("small", {"part": "widgets", "channels": ["NONE"]}),
        ("small", {"part": "writes", "offset": 2}),
        ("many", {"part": "widgets", "channels": ["SR:BPM7:X"]}),
        ("many", {"part": "writes", "offset": 30, "limit": 4}),
    ]
    for name, args in extra:
        reply = call(parts_of[name], args)
        label = ", ".join(f"{k} {v}" for k, v in args.items())
        cases.append({"name": f"{name}: {label}", "record": name, "args": args, **reply_fields(reply)})
    args = {"part": "widgets", "channels": ["SR:A"]}
    while args is not None:  # a narrowed walk, following next verbatim
        reply = call(parts_of["narrowed"], args)
        label = ", ".join(f"{k} {v}" for k, v in args.items())
        cases.append({"name": f"narrowed: {label}", "record": "narrowed", "args": args, **reply_fields(reply)})
        args = json.loads(reply).get("next")
    for name, parts in parts_of.items():
        if parts.kind == "tool":
            cases += walk(name, parts)
    for name, args in [
        ("tool", {"part": "curves", "offset": 1, "limit": 1}),
        ("tool", {"part": "column", "column": "s", "offset": 1, "limit": 2}),
    ]:
        reply = call(parts_of[name], args)
        label = ", ".join(f"{k} {v}" for k, v in args.items())
        cases.append({"name": f"{name}: {label}", "record": name, "args": args, **reply_fields(reply)})
    errors = [
        ("small", {"part": "widgets", "offset": 5}),
        ("small", {"part": "widgets", "chunk": 0}),
        ("small", {"part": "writes", "channels": ["SR:BEAM:CURRENT"]}),
        ("small", {"part": "channels", "limit": 0}),
        ("small", {"part": "header", "chunk": 0}),
        ("small", {"part": "everything"}),
        ("small", {"part": "widgets", "channels": ["SR:" + "L" * CHANNELS_ARG_BYTES]}),
        ("small", {"part": "curves"}),
        ("small", {"part": "column", "column": "i"}),
        ("small", {"part": "widgets", "column": "i"}),
        ("tool", {"part": "widgets"}),
        ("tool", {"part": "writes"}),
        ("tool", {"part": "channels", "channels": ["SR:BPM:X"]}),
        ("tool", {"part": "curves", "offset": 3}),
        ("tool", {"part": "curves", "column": "i"}),
        ("tool", {"part": "column"}),
        ("tool", {"part": "column", "column": "none"}),
        ("tool", {"part": "column", "column": "L" * COLUMN_ARG_BYTES}),
        ("tool", {"part": "column", "column": "i", "offset": 5}),
        ("tool", {"part": "column", "column": "i", "chunk": 0}),
    ]
    for name, args in errors:
        try:
            call(parts_of[name], args)
        except ToolError:
            pass
        else:
            raise AssertionError(f"{args} should be refused")
        label = ", ".join(f"{k} {v}" for k, v in args.items())
        cases.append({"name": f"{name}: refused {label}", "record": name, "args": args, "error": True})
    names = [case["name"] for case in cases]
    assert len(names) == len(set(names)), "case names repeat"
    vectors = {
        "about": [
            "Paging vectors of get_screen_record: a held record served in pages of at most `bound` bytes.",
            "Authored in canopy (tests/canopy_mcp/fixtures/record_paging/); every other holder keeps a byte-identical copy.",
            "ASCII-only; records and replies are UTF-8 text once decoded from this file. Written by gen_vectors.py.",
            "`records` holds record texts as a page writes them (5e-7, non-ASCII unescaped); `capture` is the capture id of every case.",
            "A case with `args` null is a new capture: capture {id} and the record give the first reply. Otherwise `args` are the page arguments part, offset, limit, channels, column, chunk.",
            "A reply is compact JSON text: no insignificant whitespace, non-ASCII unescaped, keys in the order shown. replyBytes is its UTF-8 length, replySha256 the hex SHA-256 of those bytes; `reply` is shown when replyBytes <= 4096.",
            "A record without kind is a screen's: parts header, channels (the distinct channel names), widgets, writes. One with kind tool is a tool's view: parts header, channels (the record's channel objects, repeats included), curves, and column, the numbers of the column named by column.",
            "Widgets, writes, a tool's channels and curves and a column's numbers are written as their own text from the record; a screen's channel name as its JSON string.",
            "A screen's header is the record's own members but widgets and writes, in record order, then widgetCount, writeCount, channelCount; a tool's is its members but channels, curves and columns, then channelCount, curveCount.",
            "A page takes items from offset while the reply with them, and with next when items remain, is at most `bound` bytes; limit caps their number.",
            "An item that does not fit a page alone comes in chunks: pieces of its text of at most `chunkTextBytes` bytes once escaped as a JSON string, cut greedily on code points; joined they give the item exactly.",
            "The header comes whole, in the first reply and under part header alike, when its text is at most `headerWholeBytes` bytes; a larger one is null in the first reply beside headerChunks, and comes in that many chunks under part header.",
            "next carries every argument of the following call: part, offset, inside a chunked item chunk, on a narrowed page channels, and on a page of part column column; it is absent on the last page. channels (part widgets only) narrows widgets to those holding one of the names; offset and total count the narrowed list.",
            "A case with error true is refused: a part the record's kind does not have, offset past total, chunk of an item that comes whole, channels outside widgets or longer than `channelsArgBytes` bytes as compact JSON, limit below 1, an unknown part, part column without column, column with another part, longer than `columnArgBytes` bytes as compact JSON or of no column of the record.",
        ],
        "bound": INLINE_RECORD_BYTES,
        "chunkTextBytes": CHUNK_TEXT_BYTES,
        "headerWholeBytes": HEADER_WHOLE_BYTES,
        "channelsArgBytes": CHANNELS_ARG_BYTES,
        "columnArgBytes": COLUMN_ARG_BYTES,
        "capture": CAPTURE,
        "records": RECORDS,
        "cases": cases,
    }
    OUT.write_text(json.dumps(vectors, ensure_ascii=True, indent=2) + "\n", encoding="ascii")


if __name__ == "__main__":
    main()
