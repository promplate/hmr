"""Process-local telemetry: just enough to defer publication and explain what happened.

The in-flight request count is not diagnostics, it is the safety interlock: a source
swap while a request is mid-flight would let one request observe two different
versions of the same module.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from collections import deque
from inspect import AGEN_CLOSED, getasyncgenstate, isasyncgen
from typing import Any
from weakref import WeakSet

_LOCK = threading.RLock()
_STARTED = time.monotonic()
_EVENTS: deque[dict[str, Any]] = deque(maxlen=200)
_ACTIVE_SCOPES = 0
_ACTORS: WeakSet[Any] = WeakSet()


def event(kind: str, **fields: Any) -> None:
    with _LOCK:
        _EVENTS.append({"t": time.monotonic(), "kind": kind, **fields})


def scope_enter(actor) -> None:
    global _ACTIVE_SCOPES
    with _LOCK:
        _ACTORS.add(actor)
        _ACTIVE_SCOPES += 1


def scope_exit() -> None:
    global _ACTIVE_SCOPES
    with _LOCK:
        _ACTIVE_SCOPES -= 1


def _streams(actor) -> int:
    # @xo.generator returns a handle before decoding finishes. Clients can drop it
    # before the last batch step, or keep reading buffered chunks after that step.
    scheduler = getattr(getattr(actor, "_model", None), "_batch_scheduler", None)
    decoding = sum(1 for name in ("_waiting_queue", "_running_queue") for req in getattr(scheduler, name, ()) if req.stream)
    # Cancelling an in-flight __xoscar_next__ can leave a closed generator registered.
    handles = sum(1 for gen in getattr(actor, "_generators", {}).values() if not isasyncgen(gen) or getasyncgenstate(gen) != AGEN_CLOSED)
    return max(decoding, handles)


def active_scopes() -> int:
    with _LOCK:
        return _ACTIVE_SCOPES + sum(map(_streams, _ACTORS))


def reset_after_fork() -> None:
    """A lock held by another thread at fork time is locked forever in the child."""
    global _LOCK, _ACTIVE_SCOPES
    _LOCK = threading.RLock()
    _ACTIVE_SCOPES = 0  # no in-flight actor call survives a fork, so nothing is in flight here
    _ACTORS.clear()


def snapshot() -> dict[str, Any]:
    with _LOCK:
        return {
            "pid": os.getpid(),
            "uptime_s": time.monotonic() - _STARTED,
            "active_scopes": active_scopes(),
            "events": list(_EVENTS),
            "source_root": os.getenv("HMR_XINFERENCE_SOURCE_ROOT"),
            "orig_argv": sys.orig_argv,
        }
