"""Deadline-based dispatch of scoped reads until candidate readiness."""

import math
import select
import sys
import threading
import time
from contextlib import closing, contextmanager

TRAFFIC_PROTOCOL = "scheduled-a-reads-v3"

# Darwin sys/event.h constants omitted by Python's select module.
EVFILT_USER = -10
NOTE_TRIGGER = 0x01000000
NOTE_NSECONDS = 0x04
NOTE_CRITICAL = 0x20


class ArrivalWindow:
    def __init__(self, queue=None):
        self._queue = queue
        self._closed = threading.Event()
        self._slot_count = None

    def close(self, slot_count):
        """Wake the dispatcher, preserving every slot before this exclusive bound."""
        self._slot_count = slot_count
        self._closed.set()
        if self._queue is not None:
            wake = select.kevent(1, filter=EVFILT_USER, flags=0, fflags=NOTE_TRIGGER)
            self._queue.control([wake], 0, 0)

    def wait_for_slot(self, slot, deadline):
        while not self._closed.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            if self._queue is None:
                self._closed.wait(remaining)
            else:
                timer = select.kevent(
                    2,
                    filter=select.KQ_FILTER_TIMER,
                    flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                    fflags=NOTE_NSECONDS | NOTE_CRITICAL,
                    data=math.ceil(remaining * 1_000_000_000),
                )
                self._queue.control([timer], 1, None)
        return slot < self._slot_count


@contextmanager
def arrival_window():
    if sys.platform == "darwin":
        # A critical timer avoids macOS coalescing benchmark arrivals. The user
        # event lets a different thread interrupt the wait as soon as B is ready.
        with closing(select.kqueue()) as queue:
            wake = select.kevent(
                1, filter=EVFILT_USER, flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR
            )
            queue.control([wake], 0, 0)
            yield ArrivalWindow(queue)
    else:
        yield ArrivalWindow()
