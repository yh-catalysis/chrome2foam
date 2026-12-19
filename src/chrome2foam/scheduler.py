"""Choose which article to fetch next, spacing out requests to the same domain."""

from __future__ import annotations

from collections import deque
from typing import Generic, TypeVar
from urllib.parse import urlsplit

T = TypeVar("T")


def domain_of(url: str) -> str:
    """Return the host name of *url*, lower-cased; "" when it has none."""
    return (urlsplit(url).hostname or "").lower()


class DomainScheduler(Generic[T]):
    """Hand out items so that one domain is never fetched twice at once or too often.

    An item is ready when its domain is not being fetched and *interval* seconds
    have passed since the last fetch of that domain finished.  Among the ready
    domains, the one with the most items left goes first, so that no single
    domain is left over at the end to be fetched one by one.
    """

    def __init__(self, items: list[tuple[str, T]], interval: float) -> None:
        self.interval = interval
        # dicts keep insertion order, so ties go to the domain seen first.
        self._queues: dict[str, deque[T]] = {}
        for domain, item in items:
            self._queues.setdefault(domain, deque()).append(item)
        self._busy: set[str] = set()
        self._ready_at: dict[str, float] = {}

    def __bool__(self) -> bool:
        """Whether any item is left to hand out."""
        return bool(self._queues)

    def _ready(self, now: float) -> list[str]:
        return [
            d
            for d in self._queues
            if d not in self._busy and self._ready_at.get(d, float("-inf")) <= now
        ]

    def pop(self, now: float) -> tuple[str, T] | None:
        """Return a ready (domain, item) and mark the domain busy, or None."""
        ready = self._ready(now)
        if not ready:
            return None
        domain = max(ready, key=lambda d: len(self._queues[d]))
        queue = self._queues[domain]
        item = queue.popleft()
        if not queue:
            del self._queues[domain]
        self._busy.add(domain)
        return domain, item

    def done(self, domain: str, now: float) -> None:
        """Record that the fetch of *domain* finished at *now*."""
        self._busy.discard(domain)
        self._ready_at[domain] = now + self.interval

    def wait_time(self, now: float) -> float | None:
        """Seconds until a waiting domain becomes ready; None if all left are busy."""
        waits = [self._ready_at.get(d, now) - now for d in self._queues if d not in self._busy]
        return max(0.0, min(waits)) if waits else None
