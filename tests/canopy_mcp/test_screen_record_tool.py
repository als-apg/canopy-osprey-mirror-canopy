"""``get_screen_record``: new captures from a headless render or the operator's window, and their pages.

The paging rule is pinned by the shared vectors (``fixtures/record_paging/vectors.json``)
and, independently of them, by its properties: every reply stays within the bound, and
the pages and chunks of a capture give its record back exactly. The window form runs
against an in-process hub answered as a window would; the headless form renders the stub
viewer of the screenshot tests in a real Chromium.
"""

from __future__ import annotations

import copy
import json
import asyncio
import hashlib
from typing import Any
from pathlib import Path
from collections.abc import Callable, Awaitable

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from canopy_mcp import workspace as workspace_module
from canopy_mcp.tools import screen_record as tool_module
from canopy_mcp.config import Settings
from canopy_mcp.server import mcp
from canopy_mcp.captures import get_capture_store
from canopy_mcp.workspace import Hub
from canopy_mcp.tools.screen_record import (
    CHUNK_TEXT_BYTES,
    INLINE_RECORD_BYTES,
    page_reply,
    first_reply,
    record_parts,
)

from .test_screenshot import (  # noqa: F401  (fixtures used by name)
    BIG_WIDGETS,
    DRAWN_RECORD,
    chromium,
    _expected,
    _settings,
    stub_server,
    stub_browser,
)
from .test_workspace_hub import SAMPLE, Clock, _ready

VECTORS_PATH = Path(__file__).parent / "fixtures" / "record_paging" / "vectors.json"
VECTORS = json.loads(VECTORS_PATH.read_text(encoding="ascii"))
RECORDS: dict[str, str] = VECTORS["records"]
COUNTS = ("widgetCount", "writeCount", "channelCount")

Page = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


# --- reading a whole record back --------------------------------------------------------


async def _items(page: Page, part: str, chunked: list[str], **narrow: Any) -> list[Any]:
    """Every item of ``part``, following ``next`` verbatim; the joined text of each chunked item goes to ``chunked``."""
    out: list[Any] = []
    pieces: list[str] = []
    args: dict[str, Any] | None = {"part": part, **narrow}
    while args is not None:
        reply = await page(args)
        assert reply["available"] is True and reply["part"] == part
        if "chunk" in reply:
            assert reply["chunk"] == len(pieces)
            pieces.append(reply["text"])
            if reply["chunk"] == reply["chunks"] - 1:
                chunked.append("".join(pieces))
                out.append(json.loads(chunked[-1]))
                pieces = []
        elif part == "header":
            out.append(reply["header"])
        else:
            out.extend(reply["items"])
        args = reply.get("next")
    assert pieces == []
    return out


async def reassemble(page: Page, first: dict[str, Any]) -> tuple[dict[str, Any], list[str], list[str]]:
    """``(record, channel names, chunked item texts)`` read back from a new capture's reply through ``page``."""
    chunked: list[str] = []
    if first["header"] is None:
        (header,) = await _items(page, "header", chunked)
        assert len(chunks_of(chunked[-1])) == first["headerChunks"]
    else:
        header = dict(first["header"])
    widgets = await _items(page, "widgets", chunked)
    writes = await _items(page, "writes", chunked)
    names = await _items(page, "channels", chunked)
    assert (header["widgetCount"], header["writeCount"], header["channelCount"]) == (
        len(widgets),
        len(writes),
        len(names),
    )
    more = len(first["channels"]) < len(names)
    assert first.get("next") == ({"part": "channels", "offset": len(first["channels"])} if more else None)
    assert names[: len(first["channels"])] == first["channels"]
    record = {k: v for k, v in header.items() if k not in COUNTS}
    record["widgets"] = widgets
    record["writes"] = writes
    return record, names, chunked


def chunks_of(text: str) -> list[str]:
    from canopy_mcp.tools.screen_record import chunks

    return chunks(text)


def distinct_channels(record: dict[str, Any]) -> list[str]:
    names: dict[str, None] = {}
    for widget in record["widgets"]:
        for channel in widget.get("channels", []):
            names.setdefault(channel["name"], None)
    return list(names)


def _text(result: Any) -> str:
    (block,) = result.content
    assert len(block.text.encode("utf-8")) <= INLINE_RECORD_BYTES
    assert json.loads(block.text) == result.structured_content
    return block.text


async def call(**args: Any) -> dict[str, Any]:
    """The tool, called as FastMCP would; its one text block is within the bound and is the reply."""
    return json.loads(_text(await tool_module.get_screen_record(**args)))


def pager(capture_id: str) -> Page:
    async def page(args: dict[str, Any]) -> dict[str, Any]:
        return await call(capture=capture_id, **args)

    return page


def use(monkeypatch: pytest.MonkeyPatch, settings: Settings, hub: Hub | None = None) -> None:
    monkeypatch.setattr(tool_module, "get_settings", lambda: settings)
    if hub is not None:
        monkeypatch.setattr(workspace_module, "_hub", hub)


def held(capture_id: str, settings: Settings) -> str:
    return get_capture_store(settings.captures_dir).get(capture_id).record


# --- the shared vectors ------------------------------------------------------------------


def test_record_paging_vectors_are_ascii_with_one_final_newline() -> None:
    raw = VECTORS_PATH.read_bytes()
    raw.decode("ascii")
    assert raw.endswith(b"}\n") and not raw.endswith(b"\n\n")
    assert all(line == line.rstrip() for line in raw.decode().split("\n"))
    assert VECTORS["bound"] == INLINE_RECORD_BYTES and VECTORS["chunkTextBytes"] == CHUNK_TEXT_BYTES
    assert sorted(p.name for p in VECTORS_PATH.parent.iterdir()) == ["gen_vectors.py", "vectors.json"]


@pytest.mark.parametrize("case", VECTORS["cases"], ids=[case["name"] for case in VECTORS["cases"]])
def test_record_paging_vector(case: dict[str, Any]) -> None:
    parts = record_parts(RECORDS[case["record"]])
    args = case["args"]
    if case.get("error"):
        with pytest.raises(ToolError):
            page_reply(VECTORS["capture"], parts, **args)
        return
    if args is None:
        reply = first_reply({"id": VECTORS["capture"]}, parts)
    else:
        reply = page_reply(VECTORS["capture"], parts, **args)
    data = reply.encode("utf-8")
    assert len(data) == case["replyBytes"] <= VECTORS["bound"]
    assert hashlib.sha256(data).hexdigest() == case["replySha256"]
    if "reply" in case:
        assert json.loads(reply) == case["reply"]


@pytest.mark.parametrize("name", sorted(RECORDS))
async def test_the_pages_of_every_vector_record_give_it_back_exactly(name: str, monkeypatch) -> None:
    text = RECORDS[name]
    use(monkeypatch, Settings(drafts_dir=Path("unused")))
    capture_id = get_capture_store(None).put(text)["id"]
    parts = record_parts(text)
    first = json.loads(first_reply({"id": capture_id}, parts))
    record, names, chunked = await reassemble(pager(capture_id), first)
    assert record == json.loads(text)
    assert names == distinct_channels(json.loads(text))
    for item in chunked:  # a chunked item joins back to its own text, byte for byte
        assert item in text or json.loads(item) in names or item == parts.header


def test_every_vector_record_that_needs_them_has_chunks() -> None:
    assert any("chunk" in case["args"] for case in VECTORS["cases"] if case["args"] and not case.get("error"))
    assert any(case.get("reply", {}).get("header", 0) is None for case in VECTORS["cases"])


async def test_a_narrowed_widgets_list_reads_back_by_following_next_verbatim(monkeypatch) -> None:
    text = RECORDS["narrowed"]
    use(monkeypatch, Settings(drafts_dir=Path("unused")))
    capture_id = get_capture_store(None).put(text)["id"]
    chunked: list[str] = []
    widgets = await _items(pager(capture_id), "widgets", chunked, channels=["SR:A"])
    wanted = [w for w in json.loads(text)["widgets"] if "SR:A" in distinct_channels({"widgets": [w]})]
    assert widgets == wanted and len(chunked) == 1
    assert len(wanted) < len(json.loads(text)["widgets"])


def test_a_narrowed_next_carries_channels_on_every_page_and_chunk() -> None:
    parts = record_parts(RECORDS["narrowed"])
    args: dict[str, Any] | None = {"part": "widgets", "channels": ["SR:A"]}
    seen = 0
    while args is not None:
        reply = json.loads(page_reply("c", parts, **args))
        args = reply.get("next")
        if args is not None:
            assert args["channels"] == ["SR:A"]
            seen += 1
    assert seen >= 2


def test_the_header_comes_in_chunks_exactly_when_the_first_reply_says_so() -> None:
    from canopy_mcp.tools.screen_record import HEADER_WHOLE_BYTES

    for name, text in RECORDS.items():
        parts = record_parts(text)
        first = json.loads(first_reply({"id": "c", "record_path": "/x" * 200}, parts))
        page = json.loads(page_reply("c", parts, "header"))
        if first["header"] is None:
            assert page["chunks"] == first["headerChunks"] >= 2, name
            assert len(parts.header.encode()) > HEADER_WHOLE_BYTES
        else:
            assert "chunk" not in page and page["header"] == first["header"], name
    band = record_parts(RECORDS["header-band"])
    whole = '{"available":true,"capture":"c","part":"header","header":' + band.header + "}"
    assert len(whole.encode()) <= INLINE_RECORD_BYTES  # the band: whole would fit a page, yet it is chunked


def test_a_record_that_is_not_an_object_is_refused() -> None:
    for bad in ("[]", '{"widgets":{}}', '{"a":1} x', '{"a":1', ""):
        with pytest.raises(ValueError):
            record_parts(bad)


def test_a_malformed_record_is_a_record_error_not_a_crash() -> None:
    from canopy_mcp.tools.screen_record import RecordError

    surrogate = '{"widgets":[{"channels":[{"name":"\\ud800"}]}],"writes":[]}'
    deep = '{"widgets":[' + "[" * 100000 + "]" * 100000 + '],"writes":[]}'
    for bad in (surrogate, deep):
        with pytest.raises(RecordError):
            record_parts(bad)


def test_the_header_keeps_the_record_text_of_its_members() -> None:
    text = '{"title":"\\u00b5 °C","x":5e-7,"widgets":[],"writes":[],"truncated":null}'
    assert record_parts(text).header == (
        '{"title":"\\u00b5 °C","x":5e-7,"truncated":null,"widgetCount":0,"writeCount":0,"channelCount":0}'
    )


# --- the window form ---------------------------------------------------------------------


async def _read_window(hub: Hub, stream: Any, answer: dict[str, Any]) -> dict[str, Any]:
    """Run a window read through the tool, answering the window's event with ``answer``."""
    stream.drain()
    reading = asyncio.create_task(call())
    for _ in range(50):
        await asyncio.sleep(0)
        events = [e for e in stream.drain() if e["event"] == "read_record"]
        if events:
            break
    assert len(events) == 1
    hub.answer_record("w-A", events[0]["data"]["id"], **answer)
    return await asyncio.wait_for(reading, 5)


async def test_a_window_read_holds_the_record_as_received_and_answers_header_and_channels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub, stream = _ready()
    settings = Settings(drafts_dir=Path("unused"), workspace=True)
    use(monkeypatch, settings, hub)
    text = RECORDS["small"]
    reply = await _read_window(hub, stream, {"record": text.encode("utf-8")})
    assert reply["available"] is True and set(reply["capture"]) == {"id"}
    assert held(reply["capture"]["id"], settings) == text  # stored unchanged: 5e-7, non-ASCII unescaped
    assert reply["header"]["channelCount"] == 3 and reply["header"]["widgetCount"] == 4
    assert reply["channels"] == ["SR:BEAM:CURRENT", "loc://note", "SR:RF:FREQ"] and "next" not in reply
    assert reply == json.loads(first_reply(reply["capture"], record_parts(text)))


async def test_a_window_read_of_an_oversized_record_pages_and_chunks_back_exactly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hub, stream = _ready()
    settings = Settings(drafts_dir=Path("unused"), workspace=True, captures_dir=tmp_path / "captures")
    use(monkeypatch, settings, hub)
    text = RECORDS["oversized"]
    assert len(text.encode("utf-8")) > 3 * INLINE_RECORD_BYTES
    first = await _read_window(hub, stream, {"record": text.encode("utf-8")})
    assert Path(first["capture"]["record_path"]).read_bytes() == text.encode("utf-8")
    record, names, chunked = await reassemble(pager(first["capture"]["id"]), first)
    assert record == json.loads(text)
    assert len(chunked) == 3 and all(item in text for item in chunked[:1])
    assert chunked[0] == text[text.index('{"key":"#w1"') : text.index(',{"key":"#w2"')]


async def test_a_window_read_leaves_get_workspace_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    hub, stream = _ready()
    use(monkeypatch, Settings(drafts_dir=Path("unused"), workspace=True), hub)
    stream.drain()
    before = copy.deepcopy(hub.document())
    await _read_window(hub, stream, {"record": RECORDS["small"].encode("utf-8")})
    await _read_window(hub, stream, {"rejection": "not_a_screen"})
    assert hub.document() == before
    assert [e for e in stream.drain() if e["event"] != "read_record"] == []


@pytest.mark.parametrize("rejection", ["not_a_screen", "screen_failed"])
async def test_a_window_rejection_is_that_reason(rejection: str, monkeypatch: pytest.MonkeyPatch) -> None:
    hub, stream = _ready()
    use(monkeypatch, Settings(drafts_dir=Path("unused"), workspace=True), hub)
    assert await _read_window(hub, stream, {"rejection": rejection}) == {"available": False, "reason": rejection}


async def test_no_window_is_no_window(monkeypatch: pytest.MonkeyPatch) -> None:
    use(monkeypatch, Settings(drafts_dir=Path("unused"), workspace=True), Hub(clock=Clock(), epoch="e1"))
    assert await call() == {"available": False, "reason": "no_window"}


async def test_a_hidden_window_is_window_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    hub, stream = _ready()
    hub.report("w-A", 2, False, copy.deepcopy(SAMPLE["state"]))
    use(monkeypatch, Settings(drafts_dir=Path("unused"), workspace=True), hub)
    assert await call() == {"available": False, "reason": "window_hidden"}


async def test_a_window_without_a_stream_is_no_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    hub = Hub(clock=Clock(), epoch="e1")
    hub.claim("w-A", 1, True, copy.deepcopy(SAMPLE["state"]))
    use(monkeypatch, Settings(drafts_dir=Path("unused"), workspace=True), hub)
    assert await call() == {"available": False, "reason": "no_answer"}


async def test_a_window_nobody_answers_is_no_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workspace_module, "READ_MS", 50)
    hub, _ = _ready()
    hub.clock = lambda: asyncio.get_running_loop().time() * 1000.0
    use(monkeypatch, Settings(drafts_dir=Path("unused"), workspace=True), hub)
    assert await asyncio.wait_for(call(), 5) == {"available": False, "reason": "no_answer"}


async def test_the_workspace_off_is_workspace_off_and_asks_no_window(monkeypatch: pytest.MonkeyPatch) -> None:
    hub, stream = _ready()
    stream.drain()
    use(monkeypatch, Settings(drafts_dir=Path("unused")), hub)
    assert await call() == {"available": False, "reason": "workspace_off"}
    assert stream.drain() == []


async def test_an_unreadable_window_record_is_no_answer_and_not_held(monkeypatch: pytest.MonkeyPatch) -> None:
    hub, stream = _ready()
    use(monkeypatch, Settings(drafts_dir=Path("unused"), workspace=True), hub)
    reply = await _read_window(hub, stream, {"record": b"not json"})
    assert reply["available"] is False and reply["reason"] == "no_answer" and "detail" in reply


# --- pages of a held capture ---------------------------------------------------------------


@pytest.mark.parametrize("capture_id", ["0" * 32, "../../etc/passwd", "ABC"])
async def test_an_unknown_capture_is_unknown_capture(capture_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    use(monkeypatch, Settings(drafts_dir=Path("unused")))
    assert await call(capture=capture_id, part="widgets") == {"available": False, "reason": "unknown_capture"}


async def test_a_screenshot_capture_is_paged_too(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings = Settings(drafts_dir=Path("unused"), captures_dir=tmp_path)
    use(monkeypatch, settings)
    capture_id = get_capture_store(tmp_path).put(RECORDS["small"], b"\x89PNG")["id"]
    reply = await call(capture=capture_id, part="writes")
    assert reply["total"] == 2 and [w["channel"] for w in reply["items"]] == ["SR:SP0", "SR:SP1"]


@pytest.mark.parametrize(
    "args",
    [
        {"part": "widgets"},
        {"offset": 1},
        {"ref": "area/view", "capture": "0" * 32, "part": "widgets"},
        {"capture": "0" * 32},
        {"macros": {"A": "1"}},
    ],
)
async def test_arguments_that_name_no_call_are_tool_errors(args: dict[str, Any], monkeypatch) -> None:
    use(monkeypatch, Settings(drafts_dir=Path("unused"), workspace=True), Hub(clock=Clock(), epoch="e1"))
    with pytest.raises(ToolError):
        await tool_module.get_screen_record(**args)


async def test_the_tool_answers_over_mcp_with_one_text_block(monkeypatch: pytest.MonkeyPatch) -> None:
    use(monkeypatch, Settings(drafts_dir=Path("unused")))
    capture_id = get_capture_store(None).put(RECORDS["small"])["id"]
    async with Client(mcp) as client:
        result = await client.call_tool("get_screen_record", {"capture": capture_id, "part": "channels"})
        off = await client.call_tool("get_screen_record", {})
    assert result.structured_content == {
        "available": True,
        "capture": capture_id,
        "part": "channels",
        "offset": 0,
        "total": 3,
        "items": ["SR:BEAM:CURRENT", "loc://note", "SR:RF:FREQ"],
    }
    assert [block.text for block in result.content] == [
        json.dumps(result.structured_content, separators=(",", ":"), ensure_ascii=False)
    ]
    assert off.structured_content == {"available": False, "reason": "workspace_off"}


# --- the headless form (real Chromium, stub viewer) ----------------------------------------


@pytest.fixture
def headless(stub_browser: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:  # noqa: F811
    settings = _settings(tmp_path, None)
    use(monkeypatch, settings)
    monkeypatch.setattr(tool_module, "get_browser", lambda: stub_browser)
    return settings


@pytest.mark.parametrize("ref", ["area/view", "drafts/area/view"])
async def test_a_headless_capture_holds_the_page_record_unchanged(ref: str, headless: Settings) -> None:
    macros = {"STATUS": "mock", "SCREEN": "drawn", "RECORD": "yes"}
    reply = await call(ref=ref, macros=macros)
    expected = _expected(DRAWN_RECORD)
    assert '"origin":"headless"' in expected
    assert reply["available"] is True and held(reply["capture"]["id"], headless) == expected
    assert reply["header"]["origin"] == "headless" and reply["header"]["widgetCount"] == 1
    assert reply["channels"] == ["SR:BEAM:CURRENT"]


async def test_a_headless_capture_takes_no_picture(headless: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    from canopy_mcp.tools import screenshot as screenshot_module

    async def no_shot(*args: Any, **kwargs: Any) -> bytes:
        raise AssertionError("get_screen_record took a picture")

    monkeypatch.setattr(screenshot_module, "_shoot", no_shot)
    reply = await call(ref="area/view", macros={"STATUS": "mock", "SCREEN": "drawn", "RECORD": "yes"})
    assert reply["available"] is True


async def test_an_oversized_headless_record_pages_back_exactly(headless: Settings) -> None:
    first = await call(ref="area/view", macros={"STATUS": "mock", "SCREEN": "drawn", "RECORD": "big"})
    text = held(first["capture"]["id"], headless)
    assert len(text.encode("utf-8")) > INLINE_RECORD_BYTES
    assert first["header"]["widgetCount"] == BIG_WIDGETS
    record, names, _ = await reassemble(pager(first["capture"]["id"]), first)
    assert record == json.loads(text)
    assert len(names) == BIG_WIDGETS


async def test_a_headless_screen_that_failed_is_screen_failed(headless: Settings) -> None:
    reply = await call(ref="area/view", macros={"STATUS": "mock", "SCREEN": "failed"})
    assert reply == {"available": False, "reason": "screen_failed"}


async def test_a_viewer_without_records_is_no_answer(headless: Settings) -> None:
    reply = await call(ref="area/view", macros={"STATUS": "mock", "SCREEN": "drawn"})
    assert reply["available"] is False and reply["reason"] == "no_answer"


async def test_a_headless_capture_with_an_invalid_ref_is_a_tool_error(headless: Settings) -> None:
    with pytest.raises(ToolError):
        await call(ref="../escape")
