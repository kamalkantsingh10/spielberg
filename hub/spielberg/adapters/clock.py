"""Clock port backed by the hub's CLOCK_MONOTONIC (AD-7)."""

import time


class MonotonicClock:
    def monotonic_ns(self) -> int:
        return time.clock_gettime_ns(time.CLOCK_MONOTONIC)
