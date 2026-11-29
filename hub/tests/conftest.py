import sys
from pathlib import Path

import pytest

# Make tools/fake_node.py importable so tests reuse its frames.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))


class FakeClock:
    def __init__(self, start: int = 1_000) -> None:
        self.now = start

    def monotonic_ns(self) -> int:
        self.now += 1
        return self.now


@pytest.fixture(autouse=True)
def _private_state_dir(tmp_path, monkeypatch):
    """The hub's open-session index ($XDG_STATE_HOME/spielberg) per test, never the real one."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
