"""Clock ports: the hub's CLOCK_MONOTONIC (AD-7) and local wall-clock time."""

import time
from datetime import datetime


class MonotonicClock:
    def monotonic_ns(self) -> int:
        return time.clock_gettime_ns(time.CLOCK_MONOTONIC)

    def local_now(self) -> datetime:
        return datetime.now().astimezone()
