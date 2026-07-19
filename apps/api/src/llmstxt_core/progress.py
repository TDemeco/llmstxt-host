"""Progress reporting for a running crawl.

The crawl emits an immutable count of where it is, and a caller decides what to
do with it. Keeping the shape here, apart from the crawl loop, lets the worker
turn snapshots into rows without llmstxt_core knowing anything about storage.
"""
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

Phase = Literal["crawling", "describing", "assembling"]


@dataclass(frozen=True)
class ProgressSnapshot:
    """An immutable count of where a running crawl is. The worker turns these
    into database rows, and llmstxt_core carries no write cadence policy."""
    phase: Phase
    discovered: int
    fetched: int
    described: int


OnProgress = Callable[[ProgressSnapshot], Awaitable[None]]
