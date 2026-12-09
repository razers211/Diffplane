"""Where a request's time goes: NetBox calls, Annet runs, Prometheus queries; and the
request's NetBox read cache.

Each API request gets a fresh tally in a context variable; the clients add to it, and the
middleware in app.py logs one line per request and sends it back as a `Server-Timing` header
(shown in the browser's developer tools, Network tab, Timing). Background work (drift, deploys,
ZTP) runs outside any request and is not counted.

The same object caches the request's NetBox reads (orchestrator/netbox.py): one request often
looks up the same device or context several times. Any write empties the cache. A task started
by a request (a diff or deploy job) inherits the context variable, so the request closes its
tally when it ends: a closed one neither counts nor caches.
"""

import contextvars
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field


@dataclass
class Tally:
    calls: dict[str, int] = field(default_factory=dict)
    seconds: dict[str, float] = field(default_factory=dict)
    reads: dict = field(default_factory=dict)   # (path, params) -> NetBox response body
    open: bool = True

    def add(self, kind: str, seconds: float) -> None:
        if not self.open:
            return
        self.calls[kind] = self.calls.get(kind, 0) + 1
        self.seconds[kind] = self.seconds.get(kind, 0.0) + seconds

    def summary(self) -> str:
        return " ".join(f"{k}={self.calls[k]}/{self.seconds[k] * 1000:.0f}ms" for k in sorted(self.calls))

    def header(self, total: float) -> str:
        parts = [f'{k};dur={self.seconds[k] * 1000:.1f};desc="{self.calls[k]} calls"' for k in sorted(self.calls)]
        return ", ".join([*parts, f"total;dur={total * 1000:.1f}"])


current: ContextVar[Tally | None] = ContextVar("timing", default=None)

# reads made here may come from the NetBox client's cache shared across requests (at most
# SHARED_SECONDS old, emptied by any write the orchestrator makes). Set for every request but an
# approval (saves check against it too) and the read-only background loops; never for jobs
# (job_context), which always read NetBox itself.
shared: ContextVar[bool] = ContextVar("shared_reads", default=False)


def job_context() -> contextvars.Context:
    """The context for a job a request starts (a diff, a deploy): the request's own, with shared
    reads off, so a job always reads NetBox itself."""
    context = contextvars.copy_context()
    context.run(shared.set, False)
    return context


@contextmanager
def own_reads():
    """For a job: identical NetBox reads made at once inside the block share one call, emptied by any
    write; always NetBox itself, never the shared copy. A prepare's imports at once each read the
    same fabric, and NetBox's answers then passed the client's timeout."""
    tally = Tally()
    token = current.set(tally)
    try:
        yield
    finally:
        tally.open = False
        current.reset(token)


def request_reads() -> dict | None:
    """The current request's NetBox read cache, or None outside a request."""
    tally = current.get()
    return tally.reads if tally is not None and tally.open else None


@contextmanager
def measure(kind: str):
    """Count the enclosed call against the current request, if there is one."""
    tally = current.get()
    start = time.perf_counter()
    try:
        yield
    finally:
        if tally is not None:
            tally.add(kind, time.perf_counter() - start)
