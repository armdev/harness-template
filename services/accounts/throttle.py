"""Slowing down password guessing, without revealing which user names exist.

Failures are counted per user name as it was typed, whether or not such a user exists: after MAX_FAILURES within
WINDOW seconds, every attempt for that name is refused for LOCK seconds. Because an unknown name is throttled
exactly like a real one, the refusal says nothing about who has an account.

Kept in memory (one accounts instance; a restart forgets it). The trade-off of any lockout stays: someone who
knows a user name can keep that name locked by guessing.
"""
from __future__ import annotations

import threading

MAX_FAILURES, WINDOW, LOCK, CAPACITY = 5, 300.0, 300.0, 10_000


class Throttle:
    def __init__(self, max_failures: int = MAX_FAILURES, window: float = WINDOW, lock: float = LOCK,
                 capacity: int = CAPACITY):
        self.max_failures, self.window, self.lock, self.capacity = max_failures, window, lock, capacity
        self._failures: dict[str, list[float]] = {}        # name -> times of recent failures
        self._locked: dict[str, float] = {}                # name -> locked until
        self._guard = threading.Lock()

    @staticmethod
    def key(name: str) -> str:
        return name.strip().lower()[:64]

    def blocked(self, name: str, now: float) -> bool:
        with self._guard:
            until = self._locked.get(self.key(name))
            if until is not None and until <= now:
                del self._locked[self.key(name)]
                return False
            return until is not None

    def failed(self, name: str, now: float) -> None:
        k = self.key(name)
        with self._guard:
            recent = [t for t in self._failures.get(k, []) if now - t < self.window] + [now]
            if len(recent) >= self.max_failures:
                self._failures.pop(k, None)
                self._locked[k] = now + self.lock
            else:
                self._failures[k] = recent
            if len(self._failures) + len(self._locked) > self.capacity:      # forget the oldest: bounded memory
                for store in (self._failures, self._locked):
                    for old in list(store)[: len(store) // 2]:
                        del store[old]

    def succeeded(self, name: str) -> None:
        with self._guard:
            self._failures.pop(self.key(name), None)
