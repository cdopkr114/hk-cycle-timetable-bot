"""Per-store cooldown for failed school feeds. Only automatic refreshes wait."""

from collections import OrderedDict
from threading import Lock
from time import monotonic


class RefreshBackoff:
    """Bound memory use even if many temporary school records come and go."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._failures: OrderedDict[str, tuple[int, float]] = OrderedDict()

    def waiting(self, key: str) -> bool:
        with self._lock:
            failure = self._failures.get(key)
            return failure is not None and monotonic() < failure[1]

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)

    def failed(self, key: str) -> int:
        with self._lock:
            previous, _ = self._failures.pop(key, (0, 0.0))
            delay = min(900, max(60, previous * 2))
            self._failures[key] = (delay, monotonic() + delay)
            if len(self._failures) > 1024:
                self._failures.popitem(last=False)
            return delay
