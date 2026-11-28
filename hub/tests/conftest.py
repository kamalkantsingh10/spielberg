import sys
from pathlib import Path

# Make tools/fake_node.py importable so tests reuse its frames.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))


class FakeClock:
    def __init__(self, start: int = 1_000) -> None:
        self.now = start

    def monotonic_ns(self) -> int:
        self.now += 1
        return self.now
