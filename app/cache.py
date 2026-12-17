"""A small in-memory cache for one computed response (used by /api/status)."""

import threading
import time
from collections.abc import Callable
from typing import Generic, TypeVar

T = TypeVar("T")


class ResponseCache(Generic[T]):
    """Keeps one value for `seconds`.

    get(compute) returns the cached value while it is fresh. When it is missing or
    too old, one caller runs compute() while holding a lock; callers that arrive in
    the meantime wait for that same result instead of computing it again, so many
    open status pages cost one computation, not one each (no thundering herd).

    seconds <= 0 turns the cache off: every call computes.
    """

    def __init__(self, seconds: float, clock: Callable[[], float] = time.monotonic):
        self.seconds = seconds
        self.computed = 0              # how many times compute() ran
        self._clock = clock
        self._lock = threading.Lock()
        self._value: T | None = None
        self._expires = 0.0

    def get(self, compute: Callable[[], T]) -> T:
        if self.seconds <= 0:
            self.computed += 1
            return compute()
        with self._lock:
            if self._value is None or self._clock() >= self._expires:
                self._value = compute()
                self._expires = self._clock() + self.seconds
                self.computed += 1
            return self._value

    def clear(self) -> None:
        """Forget the value, for example after a site was added or deleted.
        If a computation is running, this waits for it, so its result is dropped too."""
        with self._lock:
            self._value = None
