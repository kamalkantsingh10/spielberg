"""Pure screen-recording bookkeeping: part names and part timing. No GStreamer here."""

from __future__ import annotations

import os
import re

from spielberg.core.ports import ScreenPart

CONTAINER_EXT = {"mp4": "mp4", "mkv": "mkv"}
_BASENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def check_basename(basename: str) -> str:
    """The caller's basename must be a plain file-name stem (no path, no % for the splitmux pattern)."""
    if not _BASENAME.match(basename) or len(basename) > 200:
        raise ValueError(f"screen basename must be letters, digits, '.', '_' or '-', got {basename!r}")
    return basename


def location_pattern(output_dir: str, basename: str, ext: str) -> str:
    """splitmuxsink's fallback location pattern (<dir>/<basename>_p%d.<ext>); the recorder names
    every fragment itself through format-location (part_filename), so this is only a default."""
    return os.path.join(output_dir, f"{check_basename(basename)}_p%d.{ext}")


def part_filename(basename: str, index: int, ext: str) -> str:
    """AD-8-like part names: the first part is <basename>.<ext>, a split adds _p2, _p3, ...
    (e.g. screen_03.mp4, screen_03_p2.mp4), like a node's split of a camera clip."""
    return f"{basename}.{ext}" if index == 1 else f"{basename}_p{index}.{ext}"


class PartBook:
    """Turns splitmuxsink fragment-opened/closed messages into ScreenParts in hub monotonic ns.

    The pipeline runs on the system monotonic clock, so a running time r maps to base_time + r.
    """

    def __init__(self, basename: str, ext: str, base_time_ns: int) -> None:
        self.basename = check_basename(basename)
        self.ext = ext
        self.base_time_ns = base_time_ns
        self._parts: list[ScreenPart] = []

    @property
    def parts(self) -> list[ScreenPart]:
        return list(self._parts)

    def _index_of(self, location: str) -> int:
        name = os.path.basename(location)
        m = re.fullmatch(re.escape(self.basename) + r"(?:_p([2-9]|[1-9][0-9]+))?\." + re.escape(self.ext), name)
        if not m:
            raise ValueError(f"unexpected part file {name!r} for basename {self.basename!r}")
        return int(m.group(1)) if m.group(1) else 1

    def opened(self, location: str, running_time_ns: int) -> ScreenPart:
        index = self._index_of(location)
        part = ScreenPart(
            index=index,
            filename=part_filename(self.basename, index, self.ext),
            base_time_ns=self.base_time_ns,
            start_hub_ns=self.base_time_ns + running_time_ns,
        )
        self._parts.append(part)
        return part

    def closed(self, location: str, running_time_ns: int) -> ScreenPart:
        index = self._index_of(location)
        for i, part in enumerate(self._parts):
            if part.index == index:
                done = ScreenPart(
                    part.index, part.filename, part.base_time_ns, part.start_hub_ns,
                    self.base_time_ns + running_time_ns,
                )
                self._parts[i] = done
                return done
        raise ValueError(f"part {index} closed but never opened")

    def close_open_parts(self, end_hub_ns: int) -> list[ScreenPart]:
        """Close any part still open (the pipeline died before splitmuxsink closed it)."""
        closed = []
        for i, part in enumerate(self._parts):
            if part.end_hub_ns is None:
                self._parts[i] = ScreenPart(part.index, part.filename, part.base_time_ns, part.start_hub_ns, end_hub_ns)
                closed.append(self._parts[i])
        return closed
