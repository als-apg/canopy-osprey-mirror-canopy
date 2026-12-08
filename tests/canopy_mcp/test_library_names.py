"""A library screen is listed and served under its file's own name: spaces and dots in it stay in its id.

The names are invented; the library holds a plain name, a space in the file name, a space
in a folder name and a dot before ``.screen.json``.
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import quote

import pytest
from starlette.testclient import TestClient

from canopy_mcp.app import create_app
from canopy_mcp.store import DraftStore, InvalidDraftId, open_stores
from canopy_mcp.config import Settings
from canopy_mcp.workspace import screen_ref
from canopy_mcp.check.refs import check_refs
from canopy_mcp.tools._common import route

FIXTURE_DIST = Path(__file__).parent / "fixtures" / "dist"

PLAIN = "sector/Plain"
SPACE_IN_FILE = "sector/My Status Panel"
SPACE_IN_FOLDER = "Rack Room/overview"
DOT_IN_STEM = "sector/ViewV2.0"
IDS = [PLAIN, SPACE_IN_FILE, SPACE_IN_FOLDER, DOT_IN_STEM]


def _doc(title: str, *children: dict) -> dict:
    geometry = {"x": 0, "y": 0, "width": 10, "height": 10}
    return {
        "schemaVersion": "1.0",
        "kind": "screen",
        "id": "t",
        "metadata": {"title": title, "source": {"type": "native"}, "size": {"width": 10, "height": 10}},
        "macros": [],
        "root": {"id": "root", "type": "group", "props": {}, "geometry": geometry, "children": list(children)},
    }


def _embed(node_id: str, file: str) -> dict:
    geometry = {"x": 0, "y": 0, "width": 1, "height": 1}
    return {"id": node_id, "type": "embedded-display", "props": {"file": file}, "geometry": geometry}


def _put(root: Path, draft_id: str, doc: dict) -> None:
    path = root / "screens" / f"{draft_id}.screen.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


@pytest.fixture
def roots(tmp_path: Path) -> tuple[Path, Path]:
    personal, library = tmp_path / "drafts", tmp_path / "library"
    for draft_id in IDS:
        _put(library, draft_id, _doc(draft_id))
    # What a library never lists: a dotfile and a directory a build leaves behind.
    _put(library, "sector/.hidden", _doc("hidden"))
    _put(library, "__pycache__/cached", _doc("cached"))
    _put(library, ".git/config", _doc("git"))
    _put(personal, "mine/view", _doc("Mine"))
    return personal, library


def _library(roots: tuple[Path, Path]) -> DraftStore:
    library = open_stores(*roots)[1]
    assert library is not None
    return library


def test_the_library_lists_every_name_as_the_file_is_spelled(roots: tuple[Path, Path]) -> None:
    library = _library(roots)

    entries = {entry["id"]: entry for entry in library.manifest()["screens"]}

    assert sorted(entries) == sorted(IDS)
    for draft_id in IDS:
        assert entries[draft_id]["path"] == f"library/screens/{draft_id}.screen.json"
        assert entries[draft_id]["title"] == draft_id
        assert entries[draft_id]["category"] == "library"


def test_a_plain_name_keeps_its_id_and_a_dotfile_or_build_leftover_is_no_screen(roots: tuple[Path, Path]) -> None:
    library = _library(roots)

    assert PLAIN in library.list()
    assert library.list() == sorted(IDS)
    with pytest.raises(InvalidDraftId):
        library.check_id("sector/.hidden")
    with pytest.raises(InvalidDraftId):
        library.check_id("../outside")
    with pytest.raises(InvalidDraftId):
        library.check_id("a//b")


@pytest.mark.parametrize("draft_id", IDS)
def test_every_listed_screen_is_read_by_its_id(roots: tuple[Path, Path], draft_id: str) -> None:
    library = _library(roots)

    doc, rev = library.read(draft_id)

    assert doc["metadata"]["title"] == draft_id
    assert library.rev(draft_id) == rev
    assert library.resolve_static(f"screens/{draft_id}.screen.json") is not None


def test_the_personal_store_keeps_the_push_grammar(roots: tuple[Path, Path]) -> None:
    personal, _ = open_stores(*roots)
    for draft_id in ("My Panel", "View2.0", "a/b c"):
        with pytest.raises(InvalidDraftId):
            personal.check_id(draft_id)
    # A file spelled so in a personal store is still no draft.
    _put(roots[0], "My Panel", _doc("spaced"))
    _put(roots[0], "dotted/View2.0", _doc("dotted"))
    assert personal.list() == ["mine/view"]


def test_the_routes_list_and_serve_every_name(roots: tuple[Path, Path]) -> None:
    settings = Settings(drafts_dir=roots[0], library_dir=roots[1], viewer_dist=FIXTURE_DIST, pv_mode="mock")
    with TestClient(create_app(settings, startup_hooks=[])) as client:
        screens = client.get("/drafts/manifest.json").json()["screens"]
        library = {s["id"]: s for s in screens if s["category"] == "library"}

        assert sorted(library) == sorted(IDS)
        for draft_id in IDS:
            # The viewer asks for the manifest path with each segment percent-encoded.
            url = "/drafts/" + quote(library[draft_id]["path"], safe="/")
            response = client.get(url)
            assert response.status_code == 200, draft_id
            assert response.json()["metadata"]["title"] == draft_id


def test_a_link_with_a_space_or_a_dot_resolves_to_the_listed_screen(roots: tuple[Path, Path]) -> None:
    library = _library(roots)
    top = _doc(
        "top",
        _embed("e1", "My Status Panel.screen.json"),
        _embed("e2", "ViewV2.0.screen.json"),
        _embed("e3", "../Rack Room/overview.screen.json"),
        _embed("e4", "Missing One.screen.json"),
    )
    _put(roots[1], "sector/top", top)

    findings = check_refs(top, library, "sector/top")

    unresolved = {f.node_id: f.reason for f in findings if f.code == "unresolved_ref"}
    assert unresolved == {"e4": "missing"}


def test_the_tools_and_the_workspace_take_the_same_ids(roots: tuple[Path, Path], monkeypatch) -> None:
    settings = Settings(drafts_dir=roots[0], library_dir=roots[1])
    for draft_id in IDS:
        store, local = route(f"library/{draft_id}", settings)
        assert store.category == "library" and local == draft_id
        assert screen_ref(f"library/{draft_id}") == f"library/{draft_id}"
        assert screen_ref(f"library/{draft_id}?a=1") == f"library/{draft_id}"
    # A draft id keeps its grammar.
    assert screen_ref("drafts/My Panel") is None
    assert screen_ref("library/sector/.hidden") is None


def test_the_library_report_holds_every_name(roots: tuple[Path, Path]) -> None:
    from canopy_mcp import report

    document = report.report_for_tree(roots[1], served_at="library")

    assert sorted(screen["id"] for screen in document["screens"]) == sorted(IDS)


def test_a_collection_may_name_a_library_screen_by_its_spelled_id() -> None:
    from canopy_mcp.collections import InvalidCollection, _screen_member

    for draft_id in IDS:
        member = _screen_member({"screen": f"library/{draft_id}"}, "m", "personal", frozenset(IDS))
        assert member == {"screen": f"library/{draft_id}"}
    with pytest.raises(InvalidCollection):
        _screen_member({"screen": "drafts/My Panel"}, "m", "personal", None)
