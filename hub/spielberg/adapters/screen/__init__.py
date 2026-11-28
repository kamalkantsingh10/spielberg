"""Screen recorder adapter. `parts` is pure; `recorder` needs system PyGObject (`gi`), so import
it explicitly (`from spielberg.adapters.screen.recorder import GstScreenRecorder`) only where used."""

from .parts import PartBook, check_basename, location_pattern, part_filename

__all__ = ["PartBook", "check_basename", "location_pattern", "part_filename"]
