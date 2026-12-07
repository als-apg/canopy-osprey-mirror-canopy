"""PV names: the one normaliser, and the channel catalog as a name directory.

A deployment has one of two name directories. Raccoon is the backend's
directory service, asked over HTTP. The channel catalog is the file
``CANOPY_CHANNELS_FILE`` names: a JSON array of channel addresses the embedding
host writes at build time, also served on ``/channels`` for PV autocomplete.

When the catalog is configured and usable it *is* the directory: ``search_pvs``
and the lint's PV pass answer from it and Raccoon is not asked. The host that
names a catalog says which channels the deployment has, and such a host often
runs a backend without Raccoon, or with a key not scoped to it. A catalog that
is unset, unreadable, not a JSON array of strings, or empty is no directory,
and the callers ask Raccoon as they do without one.

The file is parsed once and kept until its modification time or size changes,
so a call costs one ``stat``.
"""

from __future__ import annotations

import re
import json
from typing import Any
from fnmatch import fnmatchcase
from pathlib import Path
from dataclasses import dataclass

from canopy_mcp.config import Settings
from canopy_mcp.channels import LOC_PREFIX, FORMULA_PREFIX

_DROP_CONTAINS = ("${",)
_DROP_PREFIXES = (LOC_PREFIX, FORMULA_PREFIX)
_STRIP_PREFIXES = ("ca://", "pva://")

# A record field written after the record name, as in ``SR:C01:BPM1:X.DESC``.
_FIELD_SUFFIX = re.compile(r"\.[A-Z][A-Z0-9_]{0,7}$")


def normalize_pv(name: str) -> str | None:
    """The name a directory should see, or ``None`` when it is not a machine PV."""
    name = name.strip()
    if not name or any(s in name for s in _DROP_CONTAINS) or name.startswith(_DROP_PREFIXES):
        return None
    for prefix in _STRIP_PREFIXES:
        if name.startswith(prefix):
            name = name[len(prefix) :]
            break
    return name or None


@dataclass(frozen=True, slots=True)
class NameCatalog:
    """The channel catalog's names, normalised: in file order, and as a set."""

    names: tuple[str, ...]
    known: frozenset[str]

    def __contains__(self, name: object) -> bool:
        """Whether ``name`` (already normalised) is a catalog channel, or a field of one."""
        if not isinstance(name, str):
            return False
        if name in self.known:
            return True
        record = _FIELD_SUFFIX.sub("", name)
        return record != name and record in self.known

    def search(self, pattern: str) -> list[str]:
        """The names matching the glob ``pattern``, in file order.

        ``*`` matches any run of characters, ``?`` one character and ``[...]``
        one of a set; the match is case-sensitive and covers the whole name. A
        protocol prefix on the pattern is ignored, as it is on the names.
        """
        pattern = normalize_pv(pattern) or pattern.strip()
        return [name for name in self.names if fnmatchcase(name, pattern)]


_cache: dict[Path, tuple[tuple[int, int], NameCatalog | None]] = {}


def name_catalog(settings: Settings) -> NameCatalog | None:
    """The configured channel catalog, or ``None`` when there is none to answer from."""
    path = settings.channels_file
    if path is None:
        return None
    try:
        stat = path.stat()
    except OSError:
        _cache.pop(path, None)
        return None
    signature = (stat.st_mtime_ns, stat.st_size)
    cached = _cache.get(path)
    if cached is not None and cached[0] == signature:
        return cached[1]
    catalog = _read(path)
    _cache[path] = (signature, catalog)
    return catalog


def _read(path: Path) -> NameCatalog | None:
    try:
        entries: Any = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(entries, list) or not all(isinstance(entry, str) for entry in entries):
        return None
    names = tuple(dict.fromkeys(name for name in map(normalize_pv, entries) if name is not None))
    if not names:
        return None
    return NameCatalog(names, frozenset(names))
