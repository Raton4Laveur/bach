"""Thread-safe rate limiting primitives (no blocking while holding locks)."""
from __future__ import annotations

import threading
import time
from collections import defaultdict
from typing import Dict, Optional


class TokenBucket:
    """Blocking token bucket for API calls. rate = tokens/second."""

    def __init__(self, rate: float, burst: Optional[float] = None):
        self.rate = float(rate)
        self.burst = float(burst if burst is not None else max(1.0, rate))
        self.tokens = self.burst
        self.last = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, n: float = 1.0, stop: Optional[threading.Event] = None) -> bool:
        while True:
            with self._lock:
                now = time.monotonic()
                self.tokens = min(self.burst, self.tokens + (now - self.last) * self.rate)
                self.last = now
                if self.tokens >= n:
                    self.tokens -= n
                    return True
                wait = (n - self.tokens) / self.rate
            if stop is not None:
                if stop.wait(wait):
                    return False
            else:
                time.sleep(wait)


class HostGate:
    """Non-blocking per-host politeness gate: max parallel + min interval + penalties."""

    def __init__(self, default_conc: int, default_delay: float, special: Optional[dict] = None):
        self.default_conc, self.default_delay = default_conc, default_delay
        self.special = special or {}
        self._in_flight: Dict[str, int] = defaultdict(int)
        self._next_ok: Dict[str, float] = defaultdict(float)
        self._lock = threading.Lock()

    def _conc(self, host: str) -> int:
        return int(self.special.get(host, {}).get("max_concurrent", self.default_conc))

    def _delay(self, host: str) -> float:
        return float(self.special.get(host, {}).get("min_delay", self.default_delay))

    def try_acquire(self, host: str) -> bool:
        with self._lock:
            now = time.monotonic()
            if self._in_flight[host] >= self._conc(host) or now < self._next_ok[host]:
                return False
            self._in_flight[host] += 1
            self._next_ok[host] = now + self._delay(host)
            return True

    def release(self, host: str) -> None:
        with self._lock:
            if self._in_flight[host] > 0:
                self._in_flight[host] -= 1

    def penalize(self, host: str, seconds: float) -> None:
        """Honour Retry-After: no new request to this host for `seconds`."""
        with self._lock:
            self._next_ok[host] = max(self._next_ok[host], time.monotonic() + min(seconds, 600.0))


class CircuitBreaker:
    """Per-host breaker: N consecutive blocking failures -> pause; 3 pauses -> host dead for this run."""

    def __init__(self, threshold: int = 12, pause: float = 300.0, max_pauses: int = 3):
        self.threshold, self.pause, self.max_pauses = threshold, pause, max_pauses
        self._fails: Dict[str, int] = defaultdict(int)
        self._pauses: Dict[str, int] = defaultdict(int)
        self._until: Dict[str, float] = defaultdict(float)
        self._dead: set = set()
        self._lock = threading.Lock()

    def success(self, host: str) -> None:
        with self._lock:
            self._fails[host] = 0

    def failure(self, host: str) -> None:
        with self._lock:
            self._fails[host] += 1
            if self._fails[host] >= self.threshold:
                self._fails[host] = 0
                self._pauses[host] += 1
                if self._pauses[host] >= self.max_pauses:
                    self._dead.add(host)
                else:
                    self._until[host] = time.monotonic() + self.pause

    def available(self, host: str) -> bool:
        with self._lock:
            return host not in self._dead and time.monotonic() >= self._until[host]

    def dead(self, host: str) -> bool:
        with self._lock:
            return host in self._dead

    def dead_hosts(self) -> list:
        with self._lock:
            return sorted(self._dead)


class AdaptiveLimit:
    """AIMD global concurrency: +2 when errors < 5%, halve when errors > 20% (window of N results)."""

    def __init__(self, minimum: int, maximum: int, window: int = 60):
        self.minimum, self.maximum, self.window = minimum, maximum, window
        self.current = maximum
        self._results: list = []
        self._lock = threading.Lock()

    def record(self, ok: bool) -> None:
        with self._lock:
            self._results.append(ok)
            if len(self._results) < self.window:
                return
            err = self._results.count(False) / len(self._results)
            self._results.clear()
            if err < 0.05:
                self.current = min(self.maximum, self.current + 2)
            elif err > 0.20:
                self.current = max(self.minimum, self.current // 2)
