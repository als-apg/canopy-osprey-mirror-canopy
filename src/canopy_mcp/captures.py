"""The capture store: the records of screens and tools the agent tools have read, each under an id.

Every screenshot that came with a record, and every new record read, is a
capture. The store keeps the record text exactly as the page returned it; it is
never parsed and re-encoded.

With ``captures_dir`` configured (``CANOPY_CAPTURES_DIR``) a capture is the
directory ``<captures_dir>/<id>/`` holding ``record.json`` and, when a picture
came with the record (a screenshot's, or the operator's window's), ``screen.png``. The newest :data:`MAX_FILE_CAPTURES` and at most
:data:`MAX_FILE_BYTES` are kept, counted over the whole directory, so captures
written by earlier runs are pruned as well. The returned paths are absolute, so
other tools (the logbook's) can read the files. Without a directory the record
texts are held in this process's memory, the newest :data:`MAX_MEMORY_CAPTURES`,
and no picture is kept.

Capture ids are random and match :data:`CAPTURE_ID_RE`. Any other id is
unknown (:class:`UnknownCapture`, code ``unknown_capture``) before any path is
built from it, so no id names a file outside the directory.
"""

import os
import re
import shutil
import secrets
import threading
from typing import Any
from pathlib import Path
from collections import OrderedDict
from dataclasses import dataclass

from canopy_mcp.store import DIR_MODE, lock_root, make_dirs, write_atomic

#: The one pattern of a capture id: 32 lowercase hex digits.
CAPTURE_ID_RE = re.compile(r"[0-9a-f]{32}")
#: The most captures kept in ``captures_dir`` (Contract 3).
MAX_FILE_CAPTURES = 200
#: The most bytes kept in ``captures_dir``, counted over every capture in it (Contract 3).
MAX_FILE_BYTES = 256 * 1024 * 1024
#: The most captures held in memory when no directory is configured (Contract 3).
MAX_MEMORY_CAPTURES = 20
#: The file holding a capture's record text.
RECORD_NAME = "record.json"
#: The file holding a capture's picture.
IMAGE_NAME = "screen.png"

_ID_ATTEMPTS = 8


class UnknownCapture(LookupError):
    """No capture is held under the id, or the id is not of the capture pattern."""

    code = "unknown_capture"

    def __init__(self, capture_id: str):
        super().__init__(f"{self.code}: {capture_id!r}")
        self.capture_id = capture_id


@dataclass(frozen=True)
class Capture:
    """One held capture: its ``id`` and its ``record`` text as received."""

    id: str
    record: str


def is_capture_id(capture_id: object) -> bool:
    """Whether ``capture_id`` is a string of the one capture id pattern."""
    return isinstance(capture_id, str) and CAPTURE_ID_RE.fullmatch(capture_id) is not None


def new_capture_id() -> str:
    """A fresh random capture id."""
    return secrets.token_hex(16)


class CaptureStore:
    """Captures in ``directory``, or in memory when ``directory`` is ``None``.

    The file methods block; call them from a worker thread in async code.
    """

    def __init__(
        self,
        directory: Path | None,
        *,
        max_files: int = MAX_FILE_CAPTURES,
        max_bytes: int = MAX_FILE_BYTES,
        max_memory: int = MAX_MEMORY_CAPTURES,
    ):
        self.directory = Path(directory).absolute() if directory is not None else None
        self.max_files = max_files
        self.max_bytes = max_bytes
        self.max_memory = max_memory
        self._memory: OrderedDict[str, str] = OrderedDict()
        self._lock = threading.Lock()

    def put(self, record: str, image: bytes | None = None) -> dict[str, Any]:
        """Hold ``record`` (and ``image``, a PNG, in the directory) as a new capture.

        Returns ``{id}``, plus ``record_path`` and ``image_path`` when files were
        written. The oldest captures past the limits leave.
        """
        if self.directory is None:
            with self._lock:
                capture_id = new_capture_id()
                while capture_id in self._memory:
                    capture_id = new_capture_id()
                self._memory[capture_id] = record
                while len(self._memory) > self.max_memory:
                    self._memory.popitem(last=False)
            return {"id": capture_id}
        return self._write(record, image)

    def get(self, capture_id: str) -> Capture:
        """The capture held under ``capture_id``; :class:`UnknownCapture` when there is none."""
        if not is_capture_id(capture_id):
            raise UnknownCapture(str(capture_id))
        if self.directory is None:
            with self._lock:
                record = self._memory.get(capture_id)
            if record is None:
                raise UnknownCapture(capture_id)
            return Capture(capture_id, record)
        try:
            data = (self.directory / capture_id / RECORD_NAME).read_bytes()
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise UnknownCapture(capture_id) from exc
        return Capture(capture_id, data.decode("utf-8"))

    def _write(self, record: str, image: bytes | None) -> dict[str, Any]:
        directory = self.directory
        assert directory is not None
        make_dirs(directory)
        with lock_root(directory):
            for attempt in range(_ID_ATTEMPTS):
                capture_id = new_capture_id()
                path = directory / capture_id
                try:
                    os.mkdir(path, DIR_MODE)
                    break
                except FileExistsError:
                    if attempt == _ID_ATTEMPTS - 1:
                        raise
            info: dict[str, Any] = {"id": capture_id}
            try:
                if image is not None:
                    write_atomic(path / IMAGE_NAME, image)
                    info["image_path"] = str(path / IMAGE_NAME)
                write_atomic(path / RECORD_NAME, record.encode("utf-8"))
                info["record_path"] = str(path / RECORD_NAME)
            except BaseException:
                shutil.rmtree(path, ignore_errors=True)
                raise
            self._prune(directory, keep=capture_id)
        return info

    def _prune(self, directory: Path, *, keep: str) -> None:
        """Remove the oldest captures until the directory is within both limits; ``keep`` stays."""
        entries: list[tuple[int, str, int]] = []
        with os.scandir(directory) as scan:
            for entry in scan:
                if not entry.is_dir(follow_symlinks=False) or not is_capture_id(entry.name):
                    continue
                entries.append((entry.stat(follow_symlinks=False).st_mtime_ns, entry.name, _size(entry.path)))
        entries.sort()
        count = len(entries)
        total = sum(size for _, _, size in entries)
        for _, name, size in entries:
            if count <= self.max_files and total <= self.max_bytes:
                break
            if name == keep:
                continue
            shutil.rmtree(directory / name, ignore_errors=True)
            count -= 1
            total -= size


def _size(path: str) -> int:
    """Bytes of the regular files directly inside ``path``."""
    total = 0
    with os.scandir(path) as scan:
        for entry in scan:
            if entry.is_file(follow_symlinks=False):
                total += entry.stat(follow_symlinks=False).st_size
    return total


_stores: dict[Path | None, CaptureStore] = {}
_stores_lock = threading.Lock()


def get_capture_store(directory: Path | None) -> CaptureStore:
    """The one store of ``directory`` (``settings.captures_dir``) in this process."""
    key = Path(directory).absolute() if directory is not None else None
    with _stores_lock:
        store = _stores.get(key)
        if store is None:
            store = _stores[key] = CaptureStore(key)
        return store
