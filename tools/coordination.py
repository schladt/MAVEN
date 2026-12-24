"""Bounded private case locks and Fleet timing."""
from __future__ import annotations

import contextlib
from contextvars import ContextVar
import fcntl
import time


class CoordinationBusy(ValueError):
    """The bounded wait expired without acquiring the coordination lock."""


LOCK_TIMEOUT = 10.0
_timing = ContextVar('fleet_lock_timing', default=None)


@contextlib.contextmanager
def fleet_timing():
    """One aggregate file-lock wait budget per Fleet invocation; never log paths."""
    start = time.monotonic_ns()
    metrics = dict(wait_ns=0, longest_ns=0, timeouts=0)
    token = _timing.set(metrics)
    try:
        yield metrics
    finally:
        _timing.reset(token)
        metrics.update(elapsed_ms=(time.monotonic_ns() - start) // 1_000_000,
                       lock_wait_ms=round(metrics.pop('wait_ns') / 1e6, 3),
                       longest_lock_ms=round(metrics.pop('longest_ns') / 1e6, 3))


@contextlib.contextmanager
def bounded_lock(descriptor, mode, timeout, message):
    metrics = _timing.get()
    if metrics is not None:
        timeout = min(timeout, max(0, LOCK_TIMEOUT - metrics['wait_ns'] / 1e9))
    start = time.monotonic_ns()
    deadline = start + int(timeout * 1e9)
    delay = 0.005
    try:
        while True:
            try:
                fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic_ns()
                if remaining <= 0:
                    if metrics is not None:
                        metrics['timeouts'] += 1
                    raise CoordinationBusy(message) from None
                time.sleep(min(delay, remaining / 1e9))
                delay = min(delay * 2, 0.05)
    finally:
        if metrics is not None:
            acquired = time.monotonic_ns()
            metrics['wait_ns'] += acquired - start
    try:
        yield
    finally:
        if metrics is not None:
            metrics['longest_ns'] = max(metrics['longest_ns'], time.monotonic_ns() - acquired)




