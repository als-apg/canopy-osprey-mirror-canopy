"""The on-disk draft store: the only place canopy_mcp reads or writes draft screens.

Drafts live at ``<root>/screens/<id>.screen.json`` so the viewer can fetch them
with the same relative paths it uses for any screen tree. Every write is a
compare-and-replace against a *rev* (the sha256 of the file's bytes): the agent
and a human editing in the viewer can race, and a stale writer must be refused
rather than silently overwrite. Other processes write the same tree, so every
mutation runs as one synchronous section in a worker thread, under an exclusive
``flock`` on the root directory itself (``lock_root``; there is no lock file,
and the lock assumes a local filesystem). Callers do their (slow) checking
before the section and the store re-verifies the rev inside it. The store's
``asyncio.Lock`` stays in front, so one process queues its own writers without
parking threads. Files are replaced atomically (temp file in the target
directory + ``os.replace``) so a reader never sees half a document, and a
store that cannot be written answers ``ReadOnlyStore``.
"""

import os
import re
import json
import stat
import time
import errno
import fcntl
import asyncio
import hashlib
import logging
import tempfile
import threading
from typing import Any, Literal
from pathlib import Path
from contextlib import contextmanager
from collections.abc import Iterable, Iterator, Sequence

# The text rules live in canopy_mcp.text; re-exported for the callers that import them from here.
from canopy_mcp.text import (  # noqa: F401
    fully_unquoted,
    is_forbidden_char,
    has_forbidden_char,
    casefold_collisions,
)

ID_PATTERN = re.compile(r"[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*")
# One segment of an id: a directory under ``screens/`` named otherwise holds no draft.
ID_SEGMENT = re.compile(r"[A-Za-z0-9_-]+")
# The ids of a library screen: its file path below ``screens/`` less ``.screen.json``, as the
# file is spelled. A library is a tree somebody else made (converted panels keep the names
# their sources had), so a segment may also hold spaces and dots; one starting with a dot is
# a dotfile and no id. The push grammar (``ID_PATTERN``) stays what a draft is written under.
LIBRARY_ID_SEGMENT = re.compile(r"(?!\.)[A-Za-z0-9 ._-]+")
LIBRARY_ID_PATTERN = re.compile(r"(?!\.)[A-Za-z0-9 ._-]+(/(?!\.)[A-Za-z0-9 ._-]+)*")
SCREEN_SUFFIX = ".screen.json"
IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp", ".ico"})
MAX_ASSET_BYTES = 5 * 2**20
# The manifest category of a personal store, and of the read-only library served beside one.
# A library screen is ``library/<id>`` to the tools and ``/embed/library/<id>`` to the viewer,
# so a personal store with a library beside it reserves ``library`` as a first id segment.
DRAFTS = "drafts"
LIBRARY = "library"
# A library folder's channel index, ``screens/<folder>/channel-index.json``: a JSON file the
# viewer reads to find the screens that show a channel. Served as bytes, never parsed; a
# file over the cap is not served.
CHANNEL_INDEX_FILE = "channel-index.json"
MAX_CHANNEL_INDEX_BYTES = 16 * 2**20
ASSET_SEGMENT = re.compile(r"[A-Za-z0-9 ._-]+")


def id_pattern(category: str) -> re.Pattern[str]:
    """The grammar of the ids a store of manifest ``category`` lists and serves."""
    return LIBRARY_ID_PATTERN if category == LIBRARY else ID_PATTERN


# The suffixes a pushed image may carry: SVG is markup a browser executes, so it stays a draft.
PUSH_IMAGE_SUFFIXES = IMAGE_SUFFIXES - {".svg"}
# Path segments a pushed id or asset may not use: hidden names, names a command line would
# read as an option, and the leftovers of editors, interpreters and running processes. Three
# rule kinds, each compared on ``segment.casefold()`` (the tables hold folded forms): the exact
# names, a leading ``.`` or ``-``, and the endings. A deployment adds its own exact names
# (``CANOPY_LIBRARY_IGNORED_NAMES``, such as the files its build leaves out); read every rule
# through ``is_reserved_segment``, or ``is_ignored_name`` for the library's rule (no ``-``).
RESERVED_SEGMENTS = frozenset({"__pycache__", ".git", ".venv", ".pytest_cache"})
RESERVED_PREFIXES = (".", "-")
RESERVED_ENDINGS = (".swp", ".swo", ".pyc", ".pyo", ".pyd", ".log", ".pid")
# Leading signatures of the raster formats a browser or Phoebus decodes; WEBP is the
# RIFF container with ``WEBP`` at offset 8 and is checked separately.
_IMAGE_MAGIC = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"BM", b"\x00\x00\x01\x00")

# The process umask, read once at import: it can only be read by setting it, which races
# with any other thread creating files meanwhile. So this module must first be imported on
# the main thread, before worker threads start (the app imports it while it is built). New
# files get ``FILE_MODE`` and new directories ``DIR_MODE``.
UMASK = os.umask(0)
os.umask(UMASK)
FILE_MODE = 0o666 & ~UMASK
DIR_MODE = 0o777 & ~UMASK
# What ``mkdir``, ``mkstemp``, ``replace`` and ``unlink`` answer when the tree may not be written.
_READ_ONLY_ERRNOS = frozenset({errno.EROFS, errno.EACCES, errno.EPERM})

AssetStatus = Literal["written", "reused", "replaced"]

logger = logging.getLogger(__name__)

# ``(path, exception type)`` pairs ``DraftStore.manifest`` has already warned about. The
# manifest is listed again and again, so an unreadable draft warns once per process
# (across every store instance), not once per listing.
_MANIFEST_WARNED: set[tuple[Path, type[BaseException]]] = set()


def _warn_manifest_once(path: Path, exc: BaseException, consequence: str) -> None:
    key = (path, type(exc))
    if key in _MANIFEST_WARNED:
        return
    _MANIFEST_WARNED.add(key)
    logger.warning("draft manifest: %s: %s: %s (%s)", path, type(exc).__name__, exc, consequence)


# The longest description ``manifest(descriptions=True)`` returns; a library of a few
# hundred screens stays a cheap listing.
DESCRIPTION_MAX = 200

_SENTENCE_END = re.compile(r"(?<!\.\w\.)(?<=[.!?])\s(?=[A-Z])")


def summarize_description(text: object) -> str:
    """The first sentence of ``text`` on one line, cut to ``DESCRIPTION_MAX`` characters; ``""`` for a non-string."""
    if not isinstance(text, str):
        return ""
    line = " ".join(text.split())
    line = _SENTENCE_END.split(line, maxsplit=1)[0]
    if len(line) > DESCRIPTION_MAX:
        line = line[: DESCRIPTION_MAX - 1].rstrip() + "\u2026"
    return line


class InvalidDraftId(ValueError):
    """The id is not valid in this store.

    It does not match the id grammar of the store's category (``ID_PATTERN``, or
    ``LIBRARY_ID_PATTERN`` for a library), or its first segment is reserved.
    """


class DraftNotFound(LookupError):
    """No draft is stored under the id."""


class AssetRefused(ValueError):
    """``write_asset`` refused the asset; ``reason`` is invalid_ref, too_large, not_image or conflict."""

    def __init__(self, reason: str, message: str):
        self.reason = reason
        super().__init__(message)


class RevConflict(Exception):
    """One or more drafts are not at the rev the caller expected; nothing was written."""

    def __init__(self, conflicts: list[str]):
        self.conflicts = conflicts
        super().__init__(f"stale or conflicting rev for: {', '.join(conflicts)}")


class ReadOnlyStore(Exception):
    """The store may not be written: it is read-only, or its tree refused the write.

    Deliberately not an ``OSError``, so a handler for I/O failures does not swallow
    it. The message starts with ``read_only_store``, the code callers answer with.
    """

    code = "read_only_store"

    def __init__(self, detail: str):
        super().__init__(f"{self.code}: {detail}")


@contextmanager
def _refusing(path: Path | str) -> Iterator[None]:
    """Turn EROFS, EACCES and EPERM raised inside the block into ``ReadOnlyStore``."""
    try:
        yield
    except OSError as exc:
        if exc.errno in _READ_ONLY_ERRNOS:
            raise ReadOnlyStore(f"{path}: {exc.strerror or exc}") from exc
        raise


@contextmanager
def lock_root(path: Path | str, *, exclusive: bool = True) -> Iterator[None]:
    """Hold an ``flock`` on the directory ``path`` for the length of the block.

    The lock is on the directory itself, through an ``O_RDONLY`` descriptor opened
    for this block and closed at its end: no lock file is created, and a read-only
    directory can be locked. ``exclusive=False`` takes a shared lock. The call
    blocks until the lock is granted, so use it in a worker thread, never on the
    event loop. ``flock`` locks belong to the open descriptor, so two blocks in one
    process exclude each other exactly as two processes do. ``path`` must exist
    (``FileNotFoundError`` otherwise; ``make_dirs`` creates it) and be a directory.
    Yields nothing.
    """
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the lock


def make_dirs(path: Path | str) -> None:
    """Create the directory ``path`` and its missing parents with ``DIR_MODE``; fine when it exists."""
    with _refusing(path):
        Path(path).mkdir(mode=DIR_MODE, parents=True, exist_ok=True)


def write_atomic(path: Path, data: bytes) -> tuple[int, int, int]:
    """Replace ``path`` with ``data`` through a temp file beside it; returns the new file's stat key.

    The parent directory is created when missing. The file gets ``FILE_MODE``. The
    key comes from ``fstat`` of the descriptor that wrote the bytes, taken before
    the rename, which changes none of its three fields. Call it under ``lock_root``.
    """
    make_dirs(path.parent)
    with _refusing(path.parent):
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fchmod(fh.fileno(), FILE_MODE)
            os.fsync(fh.fileno())
            key = _stat_key(os.fstat(fh.fileno()))
        with _refusing(path):
            os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return key


def remove_file(path: Path) -> None:
    """Unlink ``path``; ``FileNotFoundError`` when it is absent. Call it under ``lock_root``."""
    with _refusing(path):
        os.unlink(path)


def _serialize(doc: dict[str, Any]) -> bytes:
    return (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _stat_key(st: os.stat_result) -> tuple[int, int, int]:
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _failure_key(st: os.stat_result) -> tuple[int, int, int, int, int]:
    """The stat key a failed read is remembered under: it also moves when the file's mode or owner does."""
    return (st.st_ino, st.st_mtime_ns, st.st_size, st.st_ctime_ns, st.st_mode)


# The listing cache file (``DraftStore(cache_file=...)``): its format version, and how long
# a screen that could not be read is left alone while its stat does not change.
LISTING_CACHE_VERSION = 1
FAILED_RETRY_S = 60.0
_REV = re.compile(r"[0-9a-f]{64}")


def listing_cache_path(cache_dir: Path | str, root: Path | str) -> Path:
    """The listing cache file of the store at ``root`` under ``cache_dir``: one file per resolved root."""
    name = hashlib.sha256(os.fsencode(Path(root).resolve())).hexdigest()[:16]
    return Path(cache_dir) / f"manifest-{name}.json"


def _load_listing_cache(path: Path) -> dict[str, tuple[int, int, int, int, str, str, str]]:
    """``id -> (size, mtime_ns, ino, ctime_ns, rev, title, description)`` from a listing cache file.

    ``{}`` when the file cannot be used.

    A missing or unreadable file, another version and anything that is not the
    format are all "no cache": the screens are then read as on a first start.
    """
    try:
        doc = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict) or doc.get("version") != LISTING_CACHE_VERSION:
        return {}
    screens = doc.get("screens")
    if not isinstance(screens, dict):
        return {}
    loaded = {}
    for draft_id, row in screens.items():
        if not (isinstance(row, list) and len(row) == 7):
            continue
        *numbers, rev, title, description = row
        if (
            all(type(number) is int for number in numbers)
            and isinstance(rev, str)
            and _REV.fullmatch(rev)
            and isinstance(title, str)
            and isinstance(description, str)
        ):
            loaded[draft_id] = (*numbers, rev, title, description)
    return loaded


def _read_keyed(path: Path) -> tuple[bytes, tuple[int, int, int] | None]:
    """The bytes of ``path`` and the stat key of the very file they came from.

    Both come from one descriptor, so a file swapped in at ``path`` meanwhile cannot
    lend its key to these bytes. The key is ``None`` when the file changed in place
    during the read; such bytes must not be cached.
    """
    with open(path, "rb") as fh:
        before = _stat_key(os.fstat(fh.fileno()))
        data = fh.read()
        after = _stat_key(os.fstat(fh.fileno()))
    return data, after if before == after else None


def doc_rev(doc: dict[str, Any]) -> str:
    """The rev ``doc`` will have once written: the sha256 of the bytes the store would write."""
    return _digest(_serialize(doc))


def _clean_parts(relpath: str) -> list[str] | None:
    """``relpath`` split on ``/`` when it is structurally safe, else ``None``.

    Refuses empty paths, backslashes, NUL, a leading ``/`` and any empty, ``.``
    or ``..`` segment. No percent-decoding happens here.
    """
    if not relpath or "\\" in relpath or "\x00" in relpath or relpath.startswith("/"):
        return None
    parts = relpath.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return parts


def asset_relpath_reason(relpath: str) -> Literal["invalid_ref"] | None:
    """``'invalid_ref'`` when ``relpath`` (draft-id space) cannot name a stored image, else ``None``.

    Every segment must fullmatch ``ASSET_SEGMENT``, and none may start with ``.``
    (the store serves nothing under such a name) or end in ``.screen.json``; the
    last one must carry an ``IMAGE_SUFFIXES`` suffix.
    """
    parts = _clean_parts(relpath) if isinstance(relpath, str) else None
    if parts is None:
        return "invalid_ref"
    for part in parts:
        if not ASSET_SEGMENT.fullmatch(part) or part.startswith(".") or part.lower().endswith(SCREEN_SUFFIX):
            return "invalid_ref"
    if Path(parts[-1].lower()).suffix not in IMAGE_SUFFIXES:
        return "invalid_ref"
    return None


def looks_like_image(data: bytes, suffix: str) -> bool:
    """Whether ``data`` plausibly is an image for ``suffix`` (lower-case, with the dot).

    ``.svg`` needs ``<`` as its first byte after an optional UTF-8 BOM and
    whitespace; every other image suffix accepts any known raster signature, since
    browsers decode by signature, not by name.
    """
    if suffix == ".svg":
        return data.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<")
    if suffix not in IMAGE_SUFFIXES:
        return False
    return data.startswith(_IMAGE_MAGIC) or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")


def contained_file(root: Path, relpath: Path | str) -> Path | None:
    """``root/relpath`` fully resolved, when that is a regular file inside ``root``; else ``None``.

    Symlinks are followed before the containment check, so one pointing outside
    ``root`` is refused.
    """
    try:
        base = root.resolve(strict=True)
        target = (root / relpath).resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not target.is_relative_to(base) or not target.is_file():
        return None
    return target


def is_channel_index(parts: Sequence[str]) -> bool:
    """Whether ``parts`` (a path below a store root, split on ``/``) names a folder's channel index.

    That is ``screens/<folder>/channel-index.json``, the name spelled exactly and
    the folder one level below ``screens/``; at any other depth the name is no index.
    """
    return len(parts) == 3 and parts[0] == "screens" and parts[2] == CHANNEL_INDEX_FILE


def _served_type(name: str) -> str:
    """The type a served file name says it is: the screen suffix, else its own suffix, lower case."""
    folded = name.lower()
    return SCREEN_SUFFIX if folded.endswith(SCREEN_SUFFIX) else Path(folded).suffix


def is_ignored_name(segment: str, ignored_names: Iterable[str] = ()) -> bool:
    """Whether a file or directory called ``segment`` is one a copy of the library leaves out.

    True for a name starting with ``.``, for a ``RESERVED_SEGMENTS`` name, for a name in
    ``ignored_names`` (the deployment's ``CANOPY_LIBRARY_IGNORED_NAMES``, case-folded) and
    for a name with a ``RESERVED_ENDINGS`` end, each compared on ``segment.casefold()``.
    The library listing refuses these names, and the library store neither lists nor
    serves anything under one.
    """
    folded = segment.casefold()
    return (
        folded.startswith(".")
        or folded in RESERVED_SEGMENTS
        or folded in ignored_names
        or folded.endswith(RESERVED_ENDINGS)
    )


def is_reserved_segment(segment: str, extra: Iterable[str] = ()) -> bool:
    """Whether ``segment`` is one the push grammar reserves.

    The names :func:`is_ignored_name` gives (with ``extra`` as the deployment's names)
    and, besides them, a ``RESERVED_PREFIXES`` start (``-`` is the one they lack: a
    command line would read it as an option): ``__PYCACHE__``, ``x.SWP`` and ``-rf`` are reserved. A pure check; it
    does not say whether the segment matches ``ID_PATTERN`` or ``ASSET_SEGMENT``.
    """
    return is_ignored_name(segment, extra) or segment.casefold().startswith(RESERVED_PREFIXES)


def first_forbidden_pointer(doc: Any) -> str | None:
    """The JSON pointer of the first string in ``doc`` that holds a forbidden character, else ``None``.

    Forbidden is the free-text rule of :mod:`canopy_mcp.text` (tab, LF and CR allowed).

    ``doc`` is a decoded JSON value. The walk is depth-first in document order: an
    object's members in their stored order, each key before its value, and a list by
    index. An offending value reports its own pointer; an offending key reports the
    pointer of the object that holds it, so a returned pointer never contains a
    forbidden character itself. Pointers follow RFC 6901 (``~`` is written ``~0`` and
    ``/`` is written ``~1``); the root is the empty string.
    """
    if isinstance(doc, str):
        return "" if has_forbidden_char(doc) else None
    # An explicit stack of (pointer, iterator) keeps the depth off the interpreter's.
    stack: list[tuple[str, Any]] = []
    if isinstance(doc, dict):
        stack.append(("", iter(doc.items())))
    elif isinstance(doc, list):
        stack.append(("", iter(enumerate(doc))))
    while stack:
        pointer, members = stack[-1]
        entry = next(members, None)
        if entry is None:
            stack.pop()
            continue
        key, value = entry
        if isinstance(key, str):
            if has_forbidden_char(key):
                return pointer
            token = key.replace("~", "~0").replace("/", "~1")
        else:
            token = str(key)
        child = f"{pointer}/{token}"
        if isinstance(value, str):
            if has_forbidden_char(value):
                return child
        elif isinstance(value, dict):
            stack.append((child, iter(value.items())))
        elif isinstance(value, list):
            stack.append((child, iter(enumerate(value))))
    return None


class DraftStore:
    def __init__(
        self,
        root: Path | str,
        *,
        read_only: bool = False,
        category: str = DRAFTS,
        reserved: Iterable[str] = (),
        ignored_names: Iterable[str] = (),
        cache_file: Path | str | None = None,
    ):
        self.root = Path(root)
        self.screens = self.root / "screens"
        # A read-only store refuses every mutation before it touches the disk; reads are unaffected.
        self.read_only = read_only
        # The manifest category. A store of any other category than ``drafts`` is served under
        # ``/drafts/<category>/``: its manifest paths carry that prefix and only ``screens/`` is served.
        self.category = category
        self._id_pattern = id_pattern(category)
        # First id segments this store neither lists, serves nor accepts (``check_id``).
        self.reserved = frozenset(reserved)
        # A library's deployment names (``CANOPY_LIBRARY_IGNORED_NAMES``, case-folded): no
        # path below the root that uses one is listed or served, as the listing refuses it.
        self.ignored_names = frozenset(name.casefold() for name in ignored_names)
        self._lock = asyncio.Lock()
        # path -> ((st_ino, st_mtime_ns, st_size), rev); a changed stat means re-hash.
        self._revs: dict[Path, tuple[tuple[int, int, int], str]] = {}
        # id -> (stat key, rev, title, description): what the manifest says of each screen
        # the last ``manifest()`` listed, under the stat-key rule of ``_revs``. It holds no
        # document, and a screen that is no longer listed leaves it.
        self._listed: dict[str, tuple[tuple[int, int, int], str, str, str]] = {}
        # One listing at a time, from whichever thread asks; everything below is read and
        # written under it.
        self._listing_lock = threading.Lock()
        # The last listing as ``(id, rev, title, description)`` rows in id order, the manifest
        # entries built from them (by ``descriptions``), and a count that moves when the rows do.
        self._rows: tuple[tuple[str, str | None, str, str], ...] = ()
        self._entries: dict[bool, tuple[dict[str, Any], ...]] = {}
        self._generation = 0
        # ``time.monotonic()`` at the start of the last listing, or ``None`` when a write
        # through this store (counted in ``_writes``) has made it out of date.
        self._listed_at: float | None = None
        self._writes = 0
        # id -> (failure key, when): screens the last listing could not read.
        self._failed: dict[str, tuple[tuple[int, int, int, int, int], float]] = {}
        # Where the listing is kept between runs (``None``: nowhere), what was loaded from
        # there (``None`` until the first listing, empty after it) and the ids whose listed
        # rev still comes from that file rather than from the screen's own bytes.
        self._cache_file = Path(cache_file) if cache_file is not None else None
        self._cache_refused = False
        self._loaded: dict[str, tuple[int, int, int, int, str, str, str]] | None = None
        self._unverified: set[str] = set()
        # id -> st_ctime_ns of each listed screen, kept only for the cache file.
        self._ctimes: dict[str, int] = {}

    # --- ids and paths ------------------------------------------------------

    @staticmethod
    def validate_id(draft_id: str) -> str:
        if not isinstance(draft_id, str) or not ID_PATTERN.fullmatch(draft_id):
            raise InvalidDraftId(f"invalid draft id: {draft_id!r}")
        return draft_id

    def reserves(self, draft_id: str) -> bool:
        """Whether the first segment of ``draft_id`` is one this store reserves."""
        return draft_id.split("/", 1)[0] in self.reserved

    def _check_syntax(self, draft_id: str) -> str:
        """``draft_id`` when it matches the id grammar of this store's category, else :class:`InvalidDraftId`."""
        if not isinstance(draft_id, str) or not self._id_pattern.fullmatch(draft_id):
            raise InvalidDraftId(f"invalid draft id: {draft_id!r}")
        return draft_id

    def check_id(self, draft_id: str) -> str:
        """``draft_id`` when it is valid *in this store*, else :class:`InvalidDraftId`.

        Stricter than :meth:`validate_id` by the reserved first segments, which only
        an instance knows, and looser for a library, whose ids are spelled as its
        files are. :meth:`path_for` stays syntactic, so resolving a ref that
        lands on a reserved id answers "no such file" instead of raising.
        """
        self._check_syntax(draft_id)
        if self.reserves(draft_id):
            first = draft_id.split("/", 1)[0]
            raise InvalidDraftId(f"invalid draft id: {draft_id!r} ({first!r} is reserved as a first segment)")
        return draft_id

    def path_for(self, draft_id: str) -> Path:
        self._check_syntax(draft_id)
        return self.screens / f"{draft_id}{SCREEN_SUFFIX}"

    # --- reading ------------------------------------------------------------

    def _contained(self, path: Path) -> Path | None:
        """``path`` (under the root) resolved when this store admits it (:meth:`_admitted`), else ``None``.

        Every draft read goes through here, so a file the store does not admit is
        never read, hashed, listed or served; it counts as no draft at all.
        """
        return self._admitted(path.relative_to(self.root).parts)

    def _admitted(self, parts: Sequence[str]) -> Path | None:
        """The file ``parts`` (a path below the root, split on ``/``) names, resolved, when this store admits it.

        ``None`` when it does not. Every read and every served file goes through
        here. Both stores admit only a path ``screens/<...>`` in which no segment
        below ``screens/`` starts with ``.``.

        A library admits what its listing (:mod:`canopy_mcp.listing`) lists: no
        segment is an ignored name (:func:`is_ignored_name`, with the deployment's
        names) or holds a forbidden character, nothing below the root is a
        symlink (the root itself may be one), and the file is a regular file.

        A personal store admits a regular file that resolves under its own
        ``screens/``, the directory its writes are held to; a symlink inside it is
        followed.
        """
        if len(parts) < 2 or parts[0] != "screens" or any(part.startswith(".") for part in parts[1:]):
            return None
        try:
            base = self.root.resolve(strict=True)
        except (OSError, RuntimeError):
            return None
        if self.category != LIBRARY:
            try:
                target = base.joinpath(*parts).resolve(strict=True)
            except (OSError, RuntimeError):
                return None
            return target if target.is_relative_to(base / "screens") and target.is_file() else None
        if any(
            is_ignored_name(part, self.ignored_names) or has_forbidden_char(part, in_name=True) for part in parts[1:]
        ):
            return None
        target = base.joinpath(*parts)
        try:
            for depth in range(1, len(parts) + 1):
                mode = os.lstat(base.joinpath(*parts[:depth])).st_mode
                if stat.S_ISLNK(mode):
                    return None
        except OSError:
            return None
        return target if stat.S_ISREG(mode) else None

    def _remember(self, path: Path, key: tuple[int, int, int] | None, rev: str) -> None:
        if key is None:
            self._revs.pop(path, None)
        else:
            self._revs[path] = (key, rev)

    def _rev_of(self, path: Path) -> str | None:
        target = self._contained(path)
        try:
            if target is None:
                raise FileNotFoundError(path)
            st = target.stat()
        except FileNotFoundError:
            self._revs.pop(path, None)
            return None
        cached = self._revs.get(path)
        # The cheap path: an unchanged stat answers without opening the file.
        if cached and cached[0] == _stat_key(st):
            return cached[1]
        try:
            data, key = _read_keyed(target)
        except FileNotFoundError:
            self._revs.pop(path, None)
            return None
        rev = _digest(data)
        self._remember(path, key, rev)
        return rev

    def _at_rev(self, path: Path, expect: str | None) -> bool:
        """Whether the draft at ``path`` is at ``expect`` (``None``: nothing is there).

        An entry that exists but resolves outside the store reads as no draft, yet
        it is not absent: it never matches ``None``, so a create cannot write
        through it.
        """
        if expect is None and os.path.lexists(path):
            return False
        return self._rev_of(path) == expect

    def rev(self, draft_id: str) -> str | None:
        """The current rev, or ``None`` when no such draft exists."""
        return self._rev_of(self.path_for(draft_id))

    def read(self, draft_id: str) -> tuple[dict[str, Any], str]:
        path = self.path_for(draft_id)
        target = self._contained(path)
        try:
            if target is None:
                raise FileNotFoundError(path)
            data, key = _read_keyed(target)
        except FileNotFoundError:
            raise DraftNotFound(draft_id) from None
        # Hash the bytes we parsed, so doc and rev always describe the same file state.
        rev = _digest(data)
        self._remember(path, key, rev)
        return json.loads(data), rev

    # --- writing ------------------------------------------------------------

    def _refuse_read_only(self) -> None:
        if self.read_only:
            raise ReadOnlyStore(f"{self.root} is a read-only store")

    def _write_file(self, path: Path, data: bytes) -> str:
        rev = _digest(data)
        self._revs[path] = (write_atomic(path, data), rev)
        self._touched()
        return rev

    def _touched(self) -> None:
        """A write went through this store: the next listing looks at the disk whatever its ``max_age``."""
        self._writes += 1
        self._listed_at = None

    @property
    def writes(self) -> int:
        """How many writes went through this store; a listing begun at another count may miss the latest."""
        return self._writes

    async def write(self, draft_id: str, doc: dict[str, Any], expect_rev: str | None) -> str:
        """Replace the draft if it is at ``expect_rev`` (``None``: it must not exist). Returns the new rev."""
        return (await self.write_many({draft_id: (doc, expect_rev)}))[draft_id]

    async def write_many(self, items: dict[str, tuple[dict[str, Any], str | None]]) -> dict[str, str]:
        """All-or-nothing: every rev is verified before any file is written.

        Raises ``RevConflict`` listing every conflicting id. Returns ``{id: new rev}``.
        """
        self._refuse_read_only()
        prepared = {
            draft_id: (self.path_for(draft_id), _serialize(doc), expect) for draft_id, (doc, expect) in items.items()
        }
        async with self._lock:
            return await asyncio.to_thread(self._write_many_locked, prepared)

    def _write_many_locked(self, prepared: dict[str, tuple[Path, bytes, str | None]]) -> dict[str, str]:
        make_dirs(self.root)
        with lock_root(self.root):
            # As for assets: a symlinked store root is fine, a screens/ (or any
            # directory under it) resolving elsewhere is not. Checked for every
            # draft before any directory is made or any file written.
            base = self.root.resolve(strict=True) / "screens"
            for draft_id, (path, _, _) in prepared.items():
                parent = path.parent.resolve(strict=False)
                if not parent.is_relative_to(base):
                    raise ReadOnlyStore(f"{draft_id}: its directory resolves outside the store's screens/")
            conflicts = [draft_id for draft_id, (path, _, expect) in prepared.items() if not self._at_rev(path, expect)]
            if conflicts:
                raise RevConflict(conflicts)
            return {draft_id: self._write_file(path, data) for draft_id, (path, data, _) in prepared.items()}

    async def write_asset(self, relpath: str, data: bytes, *, overwrite: bool = False) -> AssetStatus:
        """Store image ``data`` at ``screens/<relpath>``; returns written, reused or replaced.

        Raises ``AssetRefused`` with ``reason`` checked in this order: invalid_ref
        (``asset_relpath_reason``), too_large (over ``MAX_ASSET_BYTES``), not_image
        (``looks_like_image``), conflict (something on disk is in the way: a
        ``screens/`` or intermediate directory resolving outside the store, a
        symlink or non-file at the target, or a differing file without
        ``overwrite``). ``OSError`` propagates -- a dangling ``screens`` link
        surfaces as the ``FileExistsError`` pathlib raises.
        """
        self._refuse_read_only()
        if asset_relpath_reason(relpath) is not None:
            raise AssetRefused("invalid_ref", f"not a valid asset path: {relpath!r}")
        if len(data) > MAX_ASSET_BYTES:
            raise AssetRefused("too_large", f"{len(data)} bytes exceeds the {MAX_ASSET_BYTES}-byte asset limit")
        suffix = Path(relpath.split("/")[-1].lower()).suffix
        if not looks_like_image(data, suffix):
            detail = (
                "bytes are not an SVG document"
                if suffix == ".svg"
                else "bytes carry no PNG/JPEG/GIF/BMP/ICO/WEBP signature"
            )
            raise AssetRefused("not_image", detail)
        async with self._lock:
            return await asyncio.to_thread(self._write_asset_locked, relpath, data, overwrite)

    def _write_asset_locked(self, relpath: str, data: bytes, overwrite: bool) -> AssetStatus:
        target = self.screens / relpath
        make_dirs(self.root)
        with lock_root(self.root):
            make_dirs(self.screens)
            # One level below contained_file's base: a symlinked store root is fine,
            # a screens/ (or any directory under it) resolving elsewhere is not.
            base = self.root.resolve(strict=True) / "screens"
            parent = target.parent.resolve(strict=False)
            if not parent.is_relative_to(base):
                raise AssetRefused(
                    "conflict", f"{relpath}: its directory resolves to {parent}, outside the store's {base}"
                )
            if target.is_symlink():
                raise AssetRefused("conflict", f"{relpath}: a symlink is in the way at screens/{relpath}")
            if target.exists():
                if not target.is_file():
                    what = "a directory" if target.is_dir() else "a non-regular file"
                    raise AssetRefused("conflict", f"{relpath}: {what} is in the way at screens/{relpath}")
                same = target.stat().st_size == len(data) and _digest(target.read_bytes()) == _digest(data)
                if same:
                    return "reused"
                if not overwrite:
                    raise AssetRefused(
                        "conflict",
                        f"{relpath}: a different file already exists at screens/{relpath}; overwrite=true replaces it",
                    )
                self._write_file(target, data)
                return "replaced"
            self._write_file(target, data)
            return "written"

    async def delete(self, draft_id: str, expect_rev: str | None = None) -> None:
        """Remove the draft; when ``expect_rev`` is given it must match the current rev."""
        self._refuse_read_only()
        path = self.path_for(draft_id)
        async with self._lock:
            await asyncio.to_thread(self._delete_locked, draft_id, path, expect_rev)

    def _delete_locked(self, draft_id: str, path: Path, expect_rev: str | None) -> None:
        try:
            # A store whose root was never created holds no draft; deleting does not create it.
            with lock_root(self.root):
                current = self._rev_of(path)
                if current is None:
                    raise DraftNotFound(draft_id)
                if expect_rev is not None and current != expect_rev:
                    raise RevConflict([draft_id])
                remove_file(path)
                self._revs.pop(path, None)
                self._touched()
                # Drop directories the draft leaves empty, never the screens root itself.
                parent = path.parent
                while parent != self.screens and parent.is_relative_to(self.screens):
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent
        except FileNotFoundError:
            raise DraftNotFound(draft_id) from None

    # --- listing ------------------------------------------------------------

    def manifest(self, *, descriptions: bool = False, max_age: float = 0.0) -> dict[str, list[dict[str, Any]]]:
        """``{"screens": [...]}`` in the viewer's ``ManifestScreen`` shape.

        Entries carry the store's ``category``. ``path`` is what the viewer fetches under
        ``/drafts/``: ``screens/<id>.screen.json`` for a personal store, and
        ``<category>/screens/<id>.screen.json`` for any other. ``id`` is always the id
        this store reads the screen by.

        With ``descriptions``, each entry also carries ``description``: the first
        sentence of ``metadata.description``, at most ``DESCRIPTION_MAX`` characters,
        ``""`` when the screen has none. The viewer's manifest leaves it out.

        The answer is current on each call unless ``max_age`` allows otherwise
        (:meth:`listing`, which states what a listing costs). The call blocks on the
        disk, so the event loop makes it in a worker thread. The entries are the
        caller's own.
        """
        entries, _ = self.listing(descriptions=descriptions, max_age=max_age)
        return {"screens": [dict(entry) for entry in entries]}

    def listing(self, *, descriptions: bool = False, max_age: float = 0.0) -> tuple[tuple[dict[str, Any], ...], int]:
        """The manifest entries and the generation they belong to; any thread may call it, one lists at a time.

        The entries are shared between callers and must not be changed
        (:meth:`manifest` hands out copies). The generation moves exactly when the
        entries do, so two answers of one generation are the same listing.

        A listing walks the tree and takes the stat of every screen. A screen is
        opened only when its stat key ``(st_ino, st_mtime_ns, st_size)`` is not the
        one its listed rev, title and description were read under: the rule the rev
        cache follows, so a listing of an unchanged store opens no screen. A screen
        that could not be read is left alone for ``FAILED_RETRY_S`` seconds while
        its stat (mode and change time included) stays as it was.

        With ``max_age`` above zero, a listing taken less than that many seconds ago
        is answered again without looking at the disk, unless a write went through
        this store since. A change made on disk by anyone else then shows up to
        ``max_age`` seconds late.

        With a ``cache_file``, the first listing of a process takes each screen
        whose size and modification time are the ones the file recorded from the
        file instead of reading it, so a restart costs the walk and not the
        reading. The inode is deliberately not part of that rule: a tree staged
        again with the same bytes and times has new inodes. The price: a screen
        whose bytes changed between two runs without its size or modification
        time changing is listed with its old rev and title until
        :meth:`verify_adopted` has read it. Only a screen whose inode and change
        time are the recorded ones too is taken as read, since nothing rewrites a
        file without moving one of them. The rev a screen is *served* under
        (:meth:`rev`) is never taken from a file that was not read.
        """
        with self._listing_lock:
            fresh = self._listed_at is not None and max_age > 0 and time.monotonic() - self._listed_at < max_age
            if not fresh:
                self._list_tree()
            entries = self._entries.get(descriptions)
            if entries is None:
                entries = self._entries[descriptions] = self._build_entries(descriptions)
            return entries, self._generation

    def _build_entries(self, descriptions: bool) -> tuple[dict[str, Any], ...]:
        # ``path_for(id)`` under the root, spelled without building a path per screen.
        prefix = ("" if self.category == DRAFTS else f"{self.category}/") + "screens/"
        entries = []
        for draft_id, rev, title, description in self._rows:
            entry = {
                "id": draft_id,
                "kind": "ir",
                "category": self.category,
                "title": title,
                "path": f"{prefix}{draft_id}{SCREEN_SUFFIX}",
                "rev": rev,
            }
            if descriptions:
                entry["description"] = description
            entries.append(entry)
        return tuple(entries)

    def _list_tree(self) -> None:
        """Bring ``_rows`` and ``_listed`` up to the tree as it is now. Call it under ``_listing_lock``."""
        started = time.monotonic()
        writes = self._writes
        first = self._loaded is None
        if first:
            self._loaded = _load_listing_cache(self._cache_file) if self._cache_file is not None else {}
        loaded = self._loaded
        rows: list[tuple[str, str | None, str, str]] = []
        listed: dict[str, tuple[tuple[int, int, int], str, str, str]] = {}
        failed: dict[str, tuple[tuple[int, int, int, int, int], float]] = {}
        unverified: set[str] = set()
        ctimes: dict[str, int] = {}
        dirty = False
        for draft_id, found, plain in sorted(self._walk()):
            st = self._listing_stat(draft_id, found, plain)
            key = None if st is None else _stat_key(st)
            if st is not None:
                ctimes[draft_id] = st.st_ctime_ns
            known = self._listed.get(draft_id)
            if key is not None and known is not None and known[0] == key:
                # The cheap path: an unchanged stat answers without opening the file.
                listed[draft_id] = known
                _, rev, title, description = known
                if draft_id in self._unverified:
                    unverified.add(draft_id)
            elif key is not None and (kept := loaded.get(draft_id)) is not None and kept[:2] == (key[2], key[1]):
                # The file is the size and age the cache file recorded: its listing is taken from there.
                rev, title, description = kept[4:]
                listed[draft_id] = (key, rev, title, description)
                if kept[2:4] == (key[0], st.st_ctime_ns):
                    self._revs[self.path_for(draft_id)] = (key, rev)  # the very file that was read
                else:
                    unverified.add(draft_id)
                    dirty = True
            else:
                before = self._failed.get(draft_id)
                if (
                    before is not None
                    and st is not None
                    and before[0] == _failure_key(st)
                    and started - before[1] < FAILED_RETRY_S
                ):
                    failed[draft_id] = before  # it could not be read as it is; it has not changed since
                    continue
                path = self.path_for(draft_id)
                dirty = True
                try:
                    doc, rev = self.read(draft_id)
                except (DraftNotFound, FileNotFoundError):
                    continue  # no draft after all, or deleted between listing and reading
                except OSError as exc:
                    _warn_manifest_once(path, exc, "left out of the manifest")
                    if st is not None:
                        failed[draft_id] = (_failure_key(st), started)
                    continue
                except ValueError as exc:
                    _warn_manifest_once(path, exc, "listed with its id as the title")
                    doc, rev = None, self._rev_of(path)
                metadata = doc.get("metadata") if isinstance(doc, dict) else None
                if not isinstance(metadata, dict):
                    metadata = {}
                title = metadata.get("title")
                if not isinstance(title, str) or not title:
                    title = draft_id
                description = summarize_description(metadata.get("description"))
                # ``read`` remembered the stat key of the bytes it hashed, unless the file
                # changed under it; only what was read under a known key is kept.
                remembered = self._revs.get(path)
                if rev is not None and remembered is not None and remembered[1] == rev:
                    listed[draft_id] = (remembered[0], rev, title, description)
            rows.append((draft_id, rev, title, description))
        dirty = dirty or listed.keys() != (loaded.keys() if first else self._listed.keys())
        self._listed, self._failed, self._unverified, self._ctimes = listed, failed, unverified, ctimes
        self._loaded = {}
        if tuple(rows) != self._rows:
            self._rows = tuple(rows)
            self._entries = {}
            self._generation += 1
        # A write that went through the store while the tree was walked may have been missed.
        self._listed_at = started if writes == self._writes else None
        if dirty:
            self._save_listing_cache()

    def _save_listing_cache(self) -> None:
        """Write what is listed to the cache file, atomically; one that cannot be written costs nothing but the next start."""
        path = self._cache_file
        if path is None:
            return
        # A screen that has not been read yet is recorded without inode and change time, so
        # the next process does not take it as read either.
        screens = {
            draft_id: [key[2], key[1], *self._vouched(draft_id, key), rev, title, description]
            for draft_id, (key, rev, title, description) in self._listed.items()
        }
        data = json.dumps({"version": LISTING_CACHE_VERSION, "screens": screens}, ensure_ascii=False).encode("utf-8")
        tmp = None
        try:
            # Only the last directory is made: a store whose own root is absent is not created by listing it.
            path.parent.mkdir(mode=DIR_MODE, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                os.fchmod(fh.fileno(), FILE_MODE)
            os.replace(tmp, path)
        except OSError as exc:
            if tmp is not None:
                Path(tmp).unlink(missing_ok=True)
            if not self._cache_refused:
                self._cache_refused = True
                logger.info("listing cache %s not written, the listing is kept in memory only: %s", path, exc)

    def _vouched(self, draft_id: str, key: tuple[int, int, int]) -> tuple[int, int]:
        if draft_id in self._unverified:
            return (0, 0)
        return (key[0], self._ctimes.get(draft_id, 0))

    @property
    def unverified(self) -> int:
        """How many listed screens still have their rev from the cache file (:meth:`verify_adopted`)."""
        return len(self._unverified)

    def verify_adopted(self, stop: threading.Event | None = None) -> int:
        """Read every screen whose listing came from the cache file; the number found to differ.

        Each one's bytes are hashed. One that is not at the rev the cache file gave
        is forgotten, so the next listing reads it and lists it as it is (and that
        listing looks at the disk whatever its ``max_age``). One that is has its
        rev remembered, so serving it later does not hash it again. Slow on a large
        store (it reads everything once), so it runs in a thread of its own; ``stop``
        ends it early.
        """
        differing = 0
        pending: str | None = None
        while stop is None or not stop.is_set():
            with self._listing_lock:
                # A screen leaves the unread ones only once it has been read.
                self._unverified.discard(pending)
                if not self._unverified:
                    if pending is not None:
                        self._save_listing_cache()
                    break
                draft_id = pending = next(iter(self._unverified))
                known = self._listed.get(draft_id)
            if known is None:
                continue
            path = self.path_for(draft_id)
            target = self._contained(path)
            try:
                if target is None:
                    raise FileNotFoundError(path)
                data, key = _read_keyed(target)
            except OSError:
                data, key = b"", None
            if key != known[0]:
                continue  # gone, unreadable or changed since it was listed: the next listing sees that itself
            rev = _digest(data)
            if rev == known[1]:
                self._remember(path, key, rev)
                continue
            with self._listing_lock:
                if self._listed.get(draft_id) is known:
                    del self._listed[draft_id]
                    self._touched()
                    differing += 1
        return differing

    def _listing_stat(self, draft_id: str, found: str, plain: bool) -> os.stat_result | None:
        """The stat of the file a walked entry resolves to, or ``None`` when it cannot be told.

        A plain entry (``_walk``) is its own target, so one ``lstat`` of ``found``
        answers; one that has become something else since the listing, and every
        other entry, is resolved through ``_contained`` first, as every read is.
        """
        try:
            if plain:
                st = os.lstat(found)
                if stat.S_ISREG(st.st_mode):
                    return st
            target = self._contained(self.path_for(draft_id))
            return None if target is None else target.stat()
        except OSError:
            return None

    def resolve_static(self, relpath: str) -> Path | None:
        """The file under ``root`` a viewer request names, or ``None`` when it is missing or refused.

        Only draft screens and images are served, and in a library store the
        channel index of a folder (:func:`is_channel_index`) up to
        :data:`MAX_CHANNEL_INDEX_BYTES`, each only when the store admits it
        (:meth:`_admitted`: under ``screens/``, no dot name, and in a library what
        the listing lists). Anything that could leave the root -- ``..`` in any
        encoding, absolute paths, backslashes, NUL -- is refused, and so is a
        reserved first id segment under ``screens/``. Every rule applies to the
        decoded path. A link (a personal store follows those inside ``screens/``)
        is served only when it resolves to a file of the type its own name says:
        the route takes the media type and the image headers from the resolved
        file, so ``a.png -> b.screen.json`` would otherwise be served as a screen.
        """
        decoded = fully_unquoted(relpath)  # undo nested percent-encoding (%252e -> %2e -> .)
        if decoded is None:
            return None
        parts = _clean_parts(decoded)
        if parts is None:
            return None
        if len(parts) > 1 and parts[1] in self.reserved:
            return None
        if self.category == LIBRARY and is_channel_index(parts):
            target = self._admitted(parts)
            try:
                return target if target is not None and target.stat().st_size <= MAX_CHANNEL_INDEX_BYTES else None
            except OSError:
                return None
        name = parts[-1].lower()
        if not (name.endswith(SCREEN_SUFFIX) or Path(name).suffix in IMAGE_SUFFIXES):
            return None
        target = self._admitted(parts)
        return target if target is not None and _served_type(target.name) == _served_type(name) else None

    def list(self) -> list[str]:
        """Every stored draft id, sorted.

        Ids under a reserved first segment are left out, and so is any screen file
        that resolves outside the store (a symlink pointing elsewhere).
        """
        return sorted(
            draft_id
            for draft_id, _, plain in self._walk()
            if plain or self._contained(self.path_for(draft_id)) is not None
        )

    def _walk(self) -> Iterator[tuple[str, str, bool]]:
        """``(id, path, plain)`` of every entry under ``screens/`` named as a draft of this store, unordered.

        The walk is the one ``screens.rglob("*.screen.json")`` makes: it descends
        directories, never a symlink to one. It also passes over a directory whose
        name no id can hold, the reserved first segments and, in a library, every
        name the listing ignores (:func:`is_ignored_name`). An entry is yielded
        for any kind of file, so the caller decides whether it is a draft.

        ``plain`` says the directory listing itself shows a regular file with no
        symlink between the store root and it: such an entry resolves to itself
        inside the store, so it is a draft without ``_contained``. Every other
        entry (a symlink, another kind of file, anything under a symlinked
        ``screens``) is a draft only when ``_contained`` says so, which in a
        library it never does.
        """
        if not self.screens.is_dir():
            return
        direct = not self.screens.is_symlink()
        library = self.category == LIBRARY
        segment = LIBRARY_ID_SEGMENT if library else ID_SEGMENT

        def skipped(name: str) -> bool:
            # A library name its listing ignores (what a build or an editor leaves behind) holds no screen.
            return library and is_ignored_name(name, self.ignored_names)

        pending = [(os.fspath(self.screens), "")]
        while pending:
            directory, id_prefix = pending.pop()
            try:
                entries = os.scandir(directory)
            except OSError:
                continue  # removed or closed to us since its parent was listed
            with entries:
                for entry in entries:
                    name = entry.name
                    try:
                        if name.endswith(SCREEN_SUFFIX) and not skipped(name):
                            draft_id = id_prefix + name[: -len(SCREEN_SUFFIX)]
                            if self._id_pattern.fullmatch(draft_id) and not self.reserves(draft_id):
                                plain = direct and entry.is_file(follow_symlinks=False)
                                yield draft_id, entry.path, plain
                        if entry.is_dir(follow_symlinks=False) and segment.fullmatch(name) and not skipped(name):
                            if id_prefix or name not in self.reserved:
                                pending.append((entry.path, f"{id_prefix}{name}/"))
                    except OSError:
                        continue


def open_stores(
    drafts_dir: Path | str,
    library_dir: Path | str | None,
    *,
    cache_dir: Path | str | None = None,
    ignored_names: Iterable[str] = (),
) -> tuple[DraftStore, DraftStore | None]:
    """The personal store over ``drafts_dir`` and the read-only library store over ``library_dir``.

    Without a library the personal store is exactly ``DraftStore(drafts_dir)`` and
    the second item is ``None``. With one, the personal store reserves the
    ``library`` first segment, so no personal id can shadow a library screen.

    With a ``cache_dir`` each store keeps its listing between runs in a file of
    its own there (:func:`listing_cache_path`); nothing is ever written into the
    library's tree. ``ignored_names`` are the deployment's library names
    (``CANOPY_LIBRARY_IGNORED_NAMES``), given to the library store only.
    """

    def cache(root: Path | str) -> Path | None:
        return None if cache_dir is None else listing_cache_path(cache_dir, root)

    if library_dir is None:
        return DraftStore(drafts_dir, cache_file=cache(drafts_dir)), None
    return (
        DraftStore(drafts_dir, reserved=(LIBRARY,), cache_file=cache(drafts_dir)),
        DraftStore(
            library_dir,
            read_only=True,
            category=LIBRARY,
            ignored_names=ignored_names,
            cache_file=cache(library_dir),
        ),
    )
