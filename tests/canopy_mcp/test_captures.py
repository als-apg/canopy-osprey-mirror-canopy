"""The capture store and the screenshot tool's capture (Contract 3, Captures)."""

import os
from pathlib import Path

import pytest

from canopy_mcp import captures as captures_module
from canopy_mcp.tools import screenshot as screenshot_module
from canopy_mcp.config import Settings
from canopy_mcp.captures import (
    IMAGE_NAME,
    RECORD_NAME,
    CAPTURE_ID_RE,
    MAX_FILE_BYTES,
    MAX_FILE_CAPTURES,
    MAX_MEMORY_CAPTURES,
    CaptureStore,
    UnknownCapture,
    get_capture_store,
)
from tests.canopy_mcp.test_screenshot import screenshot_info

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
# Spacing, key order, escapes and non-ASCII text a re-encoding would change.
RECORD = '{"status":"complete",  "title":"Kicker \\u00e9 Δ", "widgets":[ ]}'


def test_the_limits_are_those_of_the_contract() -> None:
    assert (MAX_FILE_CAPTURES, MAX_FILE_BYTES, MAX_MEMORY_CAPTURES) == (200, 256 * 1024 * 1024, 20)


# --- files ------------------------------------------------------------------------


def test_files_hold_the_record_byte_equal_and_the_paths_are_returned(tmp_path: Path) -> None:
    store = CaptureStore(tmp_path / "captures")
    held = store.put(RECORD, PNG)

    assert CAPTURE_ID_RE.fullmatch(held["id"])
    record_path, image_path = Path(held["record_path"]), Path(held["image_path"])
    assert record_path.is_absolute() and image_path.is_absolute()
    assert record_path == tmp_path / "captures" / held["id"] / RECORD_NAME
    assert image_path == tmp_path / "captures" / held["id"] / IMAGE_NAME
    assert record_path.read_bytes() == RECORD.encode("utf-8")
    assert image_path.read_bytes() == PNG
    assert store.get(held["id"]).record == RECORD


def test_a_record_without_an_image_has_no_image_path(tmp_path: Path) -> None:
    held = CaptureStore(tmp_path).put(RECORD)
    assert "image_path" not in held
    assert not (tmp_path / held["id"] / IMAGE_NAME).exists()


def test_a_store_over_the_same_directory_reads_captures_of_an_earlier_run(tmp_path: Path) -> None:
    held = CaptureStore(tmp_path).put(RECORD, PNG)
    assert CaptureStore(tmp_path).get(held["id"]).record == RECORD


def _age(directory: Path, ids: list[str]) -> None:
    # Distinct, increasing mtimes in the order given, whatever the filesystem's resolution.
    for n, capture_id in enumerate(ids):
        os.utime(directory / capture_id, ns=(1_000_000_000 * (n + 1),) * 2)


def test_the_oldest_capture_leaves_at_the_count_limit(tmp_path: Path) -> None:
    store = CaptureStore(tmp_path, max_files=3)
    ids = [store.put(f'{{"n":{n}}}')["id"] for n in range(3)]
    _age(tmp_path, ids)

    newest = store.put(RECORD)["id"]

    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([*ids[1:], newest])
    with pytest.raises(UnknownCapture):
        store.get(ids[0])
    assert store.get(newest).record == RECORD


def test_captures_of_earlier_runs_are_counted_and_pruned(tmp_path: Path) -> None:
    earlier = [CaptureStore(tmp_path).put(RECORD)["id"] for _ in range(2)]
    _age(tmp_path, earlier)

    store = CaptureStore(tmp_path, max_files=2)
    newest = store.put(RECORD)["id"]

    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([earlier[1], newest])


def test_the_oldest_captures_leave_at_the_byte_limit(tmp_path: Path) -> None:
    big = "x" * 1000
    store = CaptureStore(tmp_path, max_bytes=2500)
    ids = [store.put(big)["id"] for _ in range(2)]
    _age(tmp_path, ids)

    newest = store.put(big, b"y" * 600)["id"]

    # 1000 + 1000 + 1600 is over 2500; dropping the oldest leaves 2600, still over.
    assert [p.name for p in tmp_path.iterdir()] == [newest]


def test_the_new_capture_stays_even_when_it_alone_is_over_the_byte_limit(tmp_path: Path) -> None:
    store = CaptureStore(tmp_path, max_bytes=10)
    held = store.put(RECORD, PNG)
    assert store.get(held["id"]).record == RECORD


def test_other_entries_of_the_directory_are_left_alone(tmp_path: Path) -> None:
    (tmp_path / "notes").mkdir()
    (tmp_path / "README").write_text("kept")
    store = CaptureStore(tmp_path, max_files=1)
    store.put(RECORD)
    store.put(RECORD)
    assert (tmp_path / "notes").is_dir() and (tmp_path / "README").read_text() == "kept"


# --- memory -----------------------------------------------------------------------


def test_without_a_directory_no_file_is_written_and_the_capture_is_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    store = CaptureStore(None)
    held = store.put(RECORD, PNG)

    assert held == {"id": held["id"]}
    assert CAPTURE_ID_RE.fullmatch(held["id"])
    assert store.get(held["id"]).record == RECORD
    assert list(tmp_path.iterdir()) == []


def test_the_oldest_capture_leaves_memory_at_the_limit() -> None:
    store = CaptureStore(None)
    ids = [store.put(f'{{"n":{n}}}')["id"] for n in range(MAX_MEMORY_CAPTURES)]
    newest = store.put(RECORD)["id"]

    with pytest.raises(UnknownCapture):
        store.get(ids[0])
    assert store.get(ids[1]).record == '{"n":1}'
    assert store.get(newest).record == RECORD


# --- unknown ids ------------------------------------------------------------------

CRAFTED = [
    "",
    "../../etc/passwd",
    "..",
    "/etc/passwd",
    "0" * 31,
    "0" * 33,
    "A" * 32,
    "0" * 31 + "/",
    "0" * 32 + "\n",
    "0" * 30 + "..",
]


@pytest.mark.parametrize("directory", [True, False])
@pytest.mark.parametrize("capture_id", [*CRAFTED, "0" * 32])
def test_an_unknown_or_crafted_id_is_unknown(directory: bool, capture_id: str, tmp_path: Path) -> None:
    root = tmp_path / "captures"
    root.mkdir()
    # A record.json outside the store a traversing id would reach.
    (tmp_path / RECORD_NAME).write_text(RECORD)
    store = CaptureStore(root if directory else None)
    store.put(RECORD)

    with pytest.raises(UnknownCapture) as raised:
        store.get(capture_id)
    assert raised.value.code == "unknown_capture"


def test_a_non_string_id_is_unknown() -> None:
    with pytest.raises(UnknownCapture):
        CaptureStore(None).get(123)  # type: ignore[arg-type]


def test_one_store_per_directory(tmp_path: Path) -> None:
    assert get_capture_store(tmp_path) is get_capture_store(tmp_path)
    assert get_capture_store(None) is get_capture_store(None)
    assert get_capture_store(tmp_path) is not get_capture_store(None)


# --- the screenshot tool ----------------------------------------------------------


def _settings(tmp: Path, captures_dir: Path | None) -> Settings:
    drafts = tmp / "drafts"
    (drafts / "screens" / "area").mkdir(parents=True, exist_ok=True)
    (drafts / "screens" / "area" / "view.screen.json").write_text(
        '{"metadata": {"title": "Area"}, "root": {"id": "root", "type": "absolute-canvas", "children": []}}'
    )
    return Settings(drafts_dir=drafts, pv_mode="mock", captures_dir=captures_dir)


def _stub_tool(monkeypatch: pytest.MonkeyPatch, settings: Settings, record: dict | None) -> None:
    async def fake_capture(browser, draft_id, macros=None, **kwargs):
        info = {"width": 1, "height": 1, "pv": "disconnected", "rendered": True}
        if record is not None:
            info["recordBytes"] = len(record["full"].encode("utf-8"))
            info["record"] = dict(record)
        return PNG, info

    monkeypatch.setattr(screenshot_module, "get_settings", lambda: settings)
    monkeypatch.setattr(screenshot_module, "get_browser", lambda: object())
    monkeypatch.setattr(screenshot_module, "capture", fake_capture)


async def test_the_screenshot_keeps_its_record_and_image_as_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_tool(monkeypatch, _settings(tmp_path, tmp_path / "captures"), {"full": RECORD, "inline": "{}"})

    result = await screenshot_module.screenshot("area/view")

    held = screenshot_info(result)["capture"]
    assert CAPTURE_ID_RE.fullmatch(held["id"])
    assert Path(held["record_path"]).read_bytes() == RECORD.encode("utf-8")
    assert Path(held["image_path"]).read_bytes() == PNG
    assert "record" not in screenshot_info(result)
    assert screenshot_info(result)["recordBytes"] == len(RECORD.encode("utf-8"))


async def test_the_screenshot_without_a_directory_holds_the_record_in_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_tool(monkeypatch, _settings(tmp_path, None), {"full": RECORD, "inline": "{}"})

    result = await screenshot_module.screenshot("area/view")

    held = screenshot_info(result)["capture"]
    assert set(held) == {"id"}
    assert get_capture_store(None).get(held["id"]).record == RECORD


async def test_a_screenshot_without_a_record_has_no_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_tool(monkeypatch, _settings(tmp_path, tmp_path / "captures"), None)

    result = await screenshot_module.screenshot("area/view")

    assert "capture" not in screenshot_info(result)
    assert not (tmp_path / "captures").exists()


async def test_a_store_that_refuses_the_write_leaves_the_screenshot_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocker = tmp_path / "captures"
    blocker.write_text("a file where the directory should be")
    _stub_tool(monkeypatch, _settings(tmp_path, blocker), {"full": RECORD, "inline": "{}"})

    result = await screenshot_module.screenshot("area/view")

    assert "capture" not in screenshot_info(result)
    assert screenshot_info(result)["recordBytes"] == len(RECORD.encode("utf-8"))


def test_the_tool_says_what_is_kept() -> None:
    doc = screenshot_module.screenshot.__doc__ or ""
    assert "nothing is saved to disk" not in doc
    assert "capture.record_path" in doc and "capture.image_path" in doc


def test_the_store_module_names_the_one_id_pattern() -> None:
    assert captures_module.CAPTURE_ID_RE.pattern == "[0-9a-f]{32}"
