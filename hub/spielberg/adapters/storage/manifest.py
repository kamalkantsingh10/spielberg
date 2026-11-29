"""Storage port: session folders, manifest.json, clips.csv and timeline.txt.

The core is the only author of the manifest (AD-6); this only validates it against
protocol/manifest.schema.json and replaces the files atomically (temp file + os.replace), so
what is on disk is complete and valid at every moment.

Single writer: the core calls this from the hub's one event loop, never concurrently, so the
fixed temp-file names can't collide.

Clip uploads (Story 1.7, protocol/http.md): chunks are appended to <filename>.part only at the
committed offset and fsynced before the upload route answers. A running SHA-256 per file is kept
in memory, so verifying at file.complete doesn't re-read a multi-GB clip (after a hub restart the
.part is re-hashed once). The upload route runs `append_chunk` in a worker thread; a lock keeps
the file and hash state consistent with `finish_file` on the event loop.

Hub restart (Story 4.3): next to each manifest, session-state.json holds what the core needs to
carry on (also atomic). Sessions may live in any folder, so an index of the unfinished session
folders (`open-sessions.json` in the hub's state dir) is kept up to date from write_manifest: a
folder joins when its first manifest is written and leaves when the manifest says `done`. At
start the app reads it with `load_open_sessions` and hands the dicts to the core.
"""

from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

from ...core.errors import PERMISSION_DENIED, UNSUPPORTED, HubError
from ...core.ports import SessionDirExists
from ..protocol_schemas import ProtocolSchemas

log = logging.getLogger("spielberg.storage")

MANIFEST_NAME = "manifest.json"
CLIPS_NAME = "clips.csv"
TIMELINE_NAME = "timeline.txt"
STATE_NAME = "session-state.json"
INDEX_NAME = "open-sessions.json"
PART_SUFFIX = ".part"
_HASH_BLOCK = 4 * 1024 * 1024


class CommitConflict(Exception):
    """append_chunk: the chunk doesn't start at the committed byte count (or the file is done)."""

    def __init__(self, committed: int) -> None:
        super().__init__(f"committed bytes are {committed}")
        self.committed = committed


class FileStorage:
    def __init__(self, schemas: ProtocolSchemas, index_path: Path | None = None) -> None:
        """index_path: open-sessions.json; None keeps no index (nothing is reloaded at start)."""
        self.schemas = schemas
        self.index_path = index_path
        # Why the index couldn't be read (None: fine or simply not there yet); the app then
        # scans the default session folder instead (scan_open_sessions).
        self.index_error: str | None = None
        self._open: list[str] = self._read_index()
        # Folders whose files couldn't be read at start (OS error): kept in the index.
        self._unreadable: list[str] = []
        self._lock = threading.Lock()
        # .part path -> (running sha256, bytes it has seen); and the total from its first chunk.
        # Both are dropped when the file is finished (verified or rejected).
        self._hashers: dict[Path, tuple[Any, int]] = {}
        self._totals: dict[Path, int] = {}

    # --- clip uploads ---------------------------------------------------------------------------

    def committed_bytes(self, session_dir: str, filename: str) -> int:
        """Bytes safely on disk: the verified file's size, else the .part's, else 0."""
        final = Path(session_dir) / filename
        with self._lock:
            if final.exists():
                return final.stat().st_size
            part = final.with_name(filename + PART_SUFFIX)
            return part.stat().st_size if part.exists() else 0

    def append_chunk(self, session_dir: str, filename: str, start: int, data: bytes,
                     total: int | None = None) -> int:
        """Append data at `start` (must equal the committed bytes, else CommitConflict), fsync,
        and return the new committed byte count. A `total` (Content-Range) other than the one the
        file's first chunk gave is a CommitConflict too."""
        final = Path(session_dir) / filename
        part = final.with_name(filename + PART_SUFFIX)
        with self._lock:
            if final.exists():
                raise CommitConflict(final.stat().st_size)
            committed = part.stat().st_size if part.exists() else 0
            if start != committed:
                raise CommitConflict(committed)
            if total is not None:
                if committed == 0 or part not in self._totals:
                    self._totals[part] = total
                elif self._totals[part] != total:
                    raise CommitConflict(committed)
            hasher, seen = self._hashers.get(part, (None, -1))
            if hasher is None or seen != committed:
                hasher, seen = _hash_file(part), committed
            try:
                with open(part, "ab") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
            except BaseException:
                # Never leave a half-written chunk counted as committed.
                with contextlib.suppress(OSError):
                    if part.exists():
                        os.truncate(part, committed)
                self._hashers.pop(part, None)
                raise
            hasher.update(data)
            self._hashers[part] = (hasher, committed + len(data))
            if committed == 0:
                _fsync_dir(part.parent)
            return committed + len(data)

    def finish_file(self, session_dir: str, filename: str, nbytes: int, sha256: str) -> str | None:
        final = Path(session_dir) / filename
        part = final.with_name(filename + PART_SUFFIX)
        with self._lock:
            if final.exists() and not part.exists():
                # Already in place (e.g. a repeated file.complete): check it, never delete it.
                size = final.stat().st_size
                if size != nbytes:
                    return f"size mismatch: {filename} has {size} bytes, node reported {nbytes}"
                digest = _hash_file(final).hexdigest()
                return None if digest == sha256 else f"sha256 mismatch: {filename} is {digest}"
            if final.exists():
                return f"{filename} already exists next to its .part; left both alone"
            if not part.exists():
                if nbytes != 0:
                    return f"nothing uploaded for {filename} (node reported {nbytes} bytes)"
                part.touch()
            size = part.stat().st_size
            hasher, seen = self._hashers.pop(part, (None, -1))
            self._totals.pop(part, None)
            if size != nbytes:
                part.unlink(missing_ok=True)
                return f"size mismatch: hub has {size} bytes, node reported {nbytes}"
            digest = (hasher if hasher is not None and seen == size else _hash_file(part)).hexdigest()
            if digest != sha256:
                part.unlink(missing_ok=True)
                return f"sha256 mismatch: hub computed {digest}, node reported {sha256}"
            os.replace(part, final)
            _fsync_dir(final.parent)
            return None

    # --- manifest + clips.csv -------------------------------------------------------------------

    def create_session_dir(self, folder: str, session_id: str) -> str:
        base = Path(folder).expanduser()
        if not base.is_absolute():
            raise HubError(UNSUPPORTED, f"folder must be an absolute path, got {folder!r}")
        path = base.resolve() / session_id
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.mkdir()
        except FileExistsError:
            raise SessionDirExists(str(path)) from None
        except PermissionError as exc:
            raise HubError(PERMISSION_DENIED, f"cannot create {path}: {exc.strerror}") from None
        except OSError as exc:
            raise HubError(UNSUPPORTED, f"cannot create {path}: {exc.strerror or exc}") from None
        return str(path)

    def write_manifest(self, session_dir: str, manifest: dict[str, Any]) -> None:
        self.schemas.validate_manifest(manifest)
        _replace(Path(session_dir) / MANIFEST_NAME, json.dumps(manifest, indent=2) + "\n")
        is_open = manifest.get("state") != "done"
        if is_open != (session_dir in self._open):
            self._set_open(session_dir, is_open)

    def write_state(self, session_dir: str, state: dict[str, Any]) -> None:
        _replace(Path(session_dir) / STATE_NAME, json.dumps(state, indent=2) + "\n")

    # --- restart: the open-session index -------------------------------------------------------

    def _read_index(self) -> list[str]:
        if self.index_path is None:
            return []
        try:
            data = json.loads(self.index_path.read_text())
            dirs = data["sessions"]
            if not isinstance(dirs, list) or not all(isinstance(d, str) for d in dirs):
                raise ValueError("sessions is not a list of folders")
            return list(dirs)
        except FileNotFoundError:
            return []  # first start: nothing open yet
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.index_error = f"{type(exc).__name__}: {exc}"[:300]
            log.warning("open-session index unreadable", extra={"path": str(self.index_path),
                                                                "error": self.index_error})
            return []

    def scan_open_sessions(self, folder: str) -> list[str]:
        """Fallback for an unreadable index: every <folder>/*/manifest.json not `done` joins it."""
        found = []
        for manifest in sorted(Path(folder).expanduser().glob(f"*/{MANIFEST_NAME}")):
            try:
                if json.loads(manifest.read_text()).get("state") != "done":
                    found.append(str(manifest.parent.resolve()))
            except (OSError, ValueError, AttributeError):
                found.append(str(manifest.parent.resolve()))  # named as skipped by the restore
        self._open = list(dict.fromkeys([*self._open, *found]))
        return found

    def _set_open(self, session_dir: str, is_open: bool) -> None:
        dirs = [*self._open, session_dir] if is_open else [d for d in self._open if d != session_dir]
        self._write_index(dirs)
        self._open = dirs  # only once it is on disk

    def _write_index(self, dirs: list[str]) -> None:
        if self.index_path is None:
            return
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        _replace(self.index_path, json.dumps({"sessions": dirs}, indent=2) + "\n")

    def load_open_sessions(self) -> list[dict[str, Any]]:
        """Every folder in the index, read for the core's restore: {path, manifest, state,
        timeline, error}. A folder that can't be read (or whose manifest fails the schema) has
        `error` set. The index is left as it is until `keep_open` (after the core's restore), so a
        kill during the restore loses nothing."""
        out = []
        if self.index_error is not None:
            out.append({"path": str(self.index_path), "manifest": None, "state": None, "timeline": None,
                        "error": f"open-session index unreadable ({self.index_error}); "
                                 "scanned the default session folder instead"})
        self._unreadable = []
        for path in self._open:
            entry: dict[str, Any] = {"path": path, "manifest": None, "state": None, "timeline": None, "error": None}
            folder = Path(path)
            try:
                manifest = json.loads((folder / MANIFEST_NAME).read_text())
                self.schemas.validate_manifest(manifest)
                entry["manifest"] = manifest
                entry["state"] = json.loads((folder / STATE_NAME).read_text())
                if not isinstance(entry["state"], dict):
                    raise ValueError(f"{STATE_NAME} is not an object")
            except Exception as exc:  # missing, unreadable, corrupt or schema-invalid
                entry["error"] = f"{type(exc).__name__}: {exc}"[:300]
                if isinstance(exc, OSError):  # may come back (a disk not mounted yet): kept
                    self._unreadable.append(path)
            with contextlib.suppress(OSError):
                entry["timeline"] = (folder / TIMELINE_NAME).read_text()
            out.append(entry)
        return out

    def keep_open(self, session_dirs: list[str]) -> None:
        """After the restore: the index holds these folders plus the ones whose files couldn't be
        read (OS error); folders skipped as corrupt drop out."""
        dirs = list(dict.fromkeys([*session_dirs, *self._unreadable]))
        self._write_index(dirs)
        self._open = dirs
        self.index_error = None

    def write_clips(self, session_dir: str, columns: list[str], rows: list[dict[str, str]]) -> None:
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
        _replace(Path(session_dir) / CLIPS_NAME, buf.getvalue())

    def write_timeline(self, session_dir: str, text: str) -> None:
        _replace(Path(session_dir) / TIMELINE_NAME, text)


def _replace(target: Path, data: str) -> None:
    """Write a temp file next to target, fsync it, rename it over target, fsync the folder."""
    tmp = target.with_name(f".{target.name}.tmp")
    try:
        with open(tmp, "w") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _fsync_dir(target.parent)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _hash_file(path: Path) -> Any:
    """sha256 of a file's current content (empty if missing)."""
    h = hashlib.sha256()
    if path.exists():
        with open(path, "rb") as f:
            while block := f.read(_HASH_BLOCK):
                h.update(block)
    return h
