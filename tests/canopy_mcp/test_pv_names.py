"""The channel catalog as a name directory: reading, caching, lookup and search."""

import os
import json
from pathlib import Path

from canopy_mcp.config import Settings
from canopy_mcp.pv_names import name_catalog, normalize_pv

CATALOG = ["SR:C01:BPM1:X", "SR:C01:BPM1:Y", "ca://SR:C02:BPM1:X", "SR:C01:BPM1:X", "loc://scratch", " "]


def _settings(path: Path | None) -> Settings:
    return Settings(channels_file=path)


def _write(path: Path, payload: object) -> Path:
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload))
    return path


def test_normalize_pv_strips_protocols_and_drops_what_is_not_a_machine_pv():
    assert normalize_pv(" ca://SR:C01:BPM1:X ") == "SR:C01:BPM1:X"
    assert normalize_pv("pva://SR:C01:BPM1:X") == "SR:C01:BPM1:X"
    assert normalize_pv("loc://x") is None
    assert normalize_pv("${P}:X") is None
    assert normalize_pv("") is None


def test_no_file_configured_is_no_catalog():
    assert name_catalog(_settings(None)) is None


def test_missing_file_is_no_catalog(tmp_path: Path):
    assert name_catalog(_settings(tmp_path / "absent.json")) is None


def test_names_are_normalised_and_deduplicated_in_file_order(tmp_path: Path):
    catalog = name_catalog(_settings(_write(tmp_path / "c.json", CATALOG)))
    assert catalog is not None
    assert catalog.names == ("SR:C01:BPM1:X", "SR:C01:BPM1:Y", "SR:C02:BPM1:X")


def test_malformed_files_are_no_catalog(tmp_path: Path):
    for n, payload in enumerate(["not json", {"names": ["A:B"]}, ["A:B", 3], [], ["loc://only"]]):
        assert name_catalog(_settings(_write(tmp_path / f"c{n}.json", payload))) is None


def test_lookup_knows_a_listed_channel_and_a_field_of_one(tmp_path: Path):
    catalog = name_catalog(_settings(_write(tmp_path / "c.json", CATALOG)))
    assert catalog is not None
    assert "SR:C01:BPM1:X" in catalog
    assert "SR:C02:BPM1:X" in catalog
    assert "SR:C01:BPM1:X.DESC" in catalog
    assert "SR:C01:BPM1:Z" not in catalog
    assert "SR:C01:BPM1:Z.DESC" not in catalog
    assert "sr:c01:bpm1:x" not in catalog
    assert "SR:C01:BPM1" not in catalog


def test_search_is_a_case_sensitive_whole_name_glob(tmp_path: Path):
    catalog = name_catalog(_settings(_write(tmp_path / "c.json", CATALOG)))
    assert catalog is not None
    assert catalog.search("SR:C01:*") == ["SR:C01:BPM1:X", "SR:C01:BPM1:Y"]
    assert catalog.search("SR:C0?:BPM1:X") == ["SR:C01:BPM1:X", "SR:C02:BPM1:X"]
    assert catalog.search("*BPM1:Y") == ["SR:C01:BPM1:Y"]
    assert catalog.search("ca://SR:C02:*") == ["SR:C02:BPM1:X"]
    assert catalog.search("SR:C01:BPM1:X") == ["SR:C01:BPM1:X"]
    assert catalog.search("BPM1") == []
    assert catalog.search("sr:c01:*") == []


def test_a_changed_file_is_read_again_and_an_unchanged_one_is_not(tmp_path: Path):
    path = _write(tmp_path / "c.json", ["A:ONE"])
    settings = _settings(path)
    first = name_catalog(settings)
    assert first is not None and first.names == ("A:ONE",)
    assert name_catalog(settings) is first

    _write(path, ["A:ONE", "A:TWO"])
    os.utime(path, ns=(1, 1))
    second = name_catalog(settings)
    assert second is not None and second.names == ("A:ONE", "A:TWO")

    path.unlink()
    assert name_catalog(settings) is None
