"""``CANOPY_HOST_SECTIONS_FILE``: the host's sidebar sections, handed to the viewer as ``config.json``'s ``hostSections``."""

from __future__ import annotations

import json
from typing import Any
from pathlib import Path
from collections.abc import Iterator

import pytest
from pydantic import ValidationError

from canopy_mcp.config import Settings, get_settings
from canopy_mcp.static import viewer_config

SECTION = {"id": "proposals", "label": "Proposals", "url": "/panel/proposals/sections/proposals"}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("CANOPY_HOST_SECTIONS_FILE", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _file(tmp_path: Path, content: Any) -> Path:
    path = tmp_path / "host-sections.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    return path


@pytest.mark.parametrize("value", [None, ""])
def test_unset_or_empty_means_no_key(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    if value is not None:
        monkeypatch.setenv("CANOPY_HOST_SECTIONS_FILE", value)
    settings = Settings()
    assert settings.host_sections == ()
    assert "hostSections" not in viewer_config(settings)


def test_unset_leaves_the_config_as_it_was() -> None:
    assert viewer_config(Settings()) == viewer_config(Settings(host_sections_file=None))


def test_the_sections_are_read_from_the_file_and_emitted_in_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sections = [
        SECTION,
        {"id": "a", "label": "x" * 40, "url": "/"},
        {"id": "0-reviews-" + "z" * 22, "label": "Röntgen reviews", "url": "/host/api/sections?kind=review&open=1"},
    ]
    monkeypatch.setenv("CANOPY_HOST_SECTIONS_FILE", str(_file(tmp_path, sections)))
    settings = get_settings()
    assert list(settings.host_sections) == sections
    assert viewer_config(settings)["hostSections"] == sections


def test_an_empty_list_means_no_key(tmp_path: Path) -> None:
    settings = Settings(host_sections_file=_file(tmp_path, []))
    assert settings.host_sections == ()
    assert "hostSections" not in viewer_config(settings)


def test_eight_sections_are_allowed_and_nine_are_not(tmp_path: Path) -> None:
    def many(count: int) -> list[dict[str, str]]:
        return [{"id": f"s{n}", "label": f"Section {n}", "url": f"/host/{n}"} for n in range(count)]

    assert len(Settings(host_sections_file=_file(tmp_path, many(8))).host_sections) == 8
    with pytest.raises(ValidationError, match="CANOPY_HOST_SECTIONS_FILE.*at most 8"):
        Settings(host_sections_file=_file(tmp_path, many(9)))


def test_a_named_file_that_is_missing_stops_the_server(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="CANOPY_HOST_SECTIONS_FILE.*cannot be read"):
        Settings(host_sections_file=tmp_path / "absent.json")


@pytest.mark.parametrize(
    ("content", "fault"),
    [
        ("{not json", "is not JSON"),
        ("", "is not JSON"),
        ({"sections": [SECTION]}, "JSON array"),
        ("null", "JSON array"),
        (["proposals"], "exactly the keys"),
        ([{"id": "proposals", "label": "Proposals"}], "exactly the keys"),
        ([{**SECTION, "icon": "star"}], "exactly the keys"),
        ([{**SECTION, "annotates": "drafts", "icon": "star"}], "exactly the keys"),
        ([{"id": "proposals", "label": "Proposals", "annotates": "drafts"}], "exactly the keys"),
        ([SECTION, SECTION], "used twice"),
    ],
)
def test_a_file_of_another_shape_stops_the_server(tmp_path: Path, content: Any, fault: str) -> None:
    with pytest.raises(ValidationError, match=f"CANOPY_HOST_SECTIONS_FILE.*{fault}"):
        Settings(host_sections_file=_file(tmp_path, content))


@pytest.mark.parametrize("section_id", ["", "Proposals", "-proposals", "pro posals", "pro_posals", "p" * 33, 7, None])
def test_an_id_outside_the_grammar_stops_the_server(tmp_path: Path, section_id: Any) -> None:
    with pytest.raises(ValidationError, match="CANOPY_HOST_SECTIONS_FILE.*id"):
        Settings(host_sections_file=_file(tmp_path, [{**SECTION, "id": section_id}]))


@pytest.mark.parametrize("label", ["", "   ", "x" * 41, 7, None, ["Proposals"]])
def test_a_label_outside_its_bounds_stops_the_server(tmp_path: Path, label: Any) -> None:
    with pytest.raises(ValidationError, match="CANOPY_HOST_SECTIONS_FILE.*label"):
        Settings(host_sections_file=_file(tmp_path, [{**SECTION, "label": label}]))


@pytest.mark.parametrize(
    "url",
    [
        "",
        "panel/proposals",
        "../proposals",
        "https://host.example/sections",
        "javascript:alert(1)",
        "//host.example/sections",
        "/panel//sections",
        "/\\host.example/sections",
        "/panel\\sections",
        "/\t/host.example/sections",
        "/panel/sections\n",
        "/panel/my sections",
        7,
        None,
    ],
)
def test_a_url_off_the_viewers_origin_stops_the_server(tmp_path: Path, url: Any) -> None:
    with pytest.raises(ValidationError, match="CANOPY_HOST_SECTIONS_FILE.*url"):
        Settings(host_sections_file=_file(tmp_path, [{**SECTION, "url": url}]))


def test_an_entry_that_annotates_the_drafts_is_passed_through(tmp_path: Path) -> None:
    sections = [
        {**SECTION, "url": "/panel/proposals/drafts", "annotates": "drafts"},
        {"id": "reviews", "label": "Reviews", "url": "/panel/reviews"},
    ]
    settings = Settings(host_sections_file=_file(tmp_path, sections))
    assert list(settings.host_sections) == sections
    assert viewer_config(settings)["hostSections"] == sections
    assert "annotates" not in viewer_config(settings)["hostSections"][1]


@pytest.mark.parametrize("annotates", ["library", "Drafts", "", " drafts", None, True, 7, ["drafts"]])
def test_annotating_anything_but_the_drafts_stops_the_server(tmp_path: Path, annotates: Any) -> None:
    with pytest.raises(ValidationError, match="CANOPY_HOST_SECTIONS_FILE.*annotates"):
        Settings(host_sections_file=_file(tmp_path, [{**SECTION, "annotates": annotates}]))
