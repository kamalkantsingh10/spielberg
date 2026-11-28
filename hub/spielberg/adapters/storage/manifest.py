"""Storage port: session folders, manifest.json and clips.csv.

The core is the only author of the manifest (AD-6); this only validates it against
protocol/manifest.schema.json and replaces the files atomically (temp file + os.replace), so
what is on disk is complete and valid at every moment.

Single writer: the core calls this from the hub's one event loop, never concurrently, so the
fixed temp-file names can't collide.
"""

from __future__ import annotations

import csv
import io
import json
import os
from pathlib import Path
from typing import Any

from ...core.errors import PERMISSION_DENIED, UNSUPPORTED, HubError
from ...core.ports import SessionDirExists
from ..protocol_schemas import ProtocolSchemas

MANIFEST_NAME = "manifest.json"
CLIPS_NAME = "clips.csv"


class FileStorage:
    def __init__(self, schemas: ProtocolSchemas) -> None:
        self.schemas = schemas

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

    def write_clips(self, session_dir: str, columns: list[str], rows: list[dict[str, str]]) -> None:
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
        _replace(Path(session_dir) / CLIPS_NAME, buf.getvalue())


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
    fd = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
