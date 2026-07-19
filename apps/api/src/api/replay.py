"""Serve a recorded crawl back from disk so a walkthrough of the app runs the
same way every time without touching the network.

A deployment can point this at a directory of recorded exchanges for one small
fictional site. Both the submit probe and the crawl then read their bytes from
that recording instead of the live internet, so a demo of the generator plays
out deterministically and the tests exercise the real crawl paths offline. The
recording is only ever reachable when a deployment explicitly names the
directory, which production never does, so no address checks change.
"""
import asyncio
import base64
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx

from llmstxt_core.fetch import CrawlLimits, Fetcher

# How long each replayed response waits before it answers. A real crawl spans
# seconds, so this spaces the recording out enough that a browser polling the
# job can watch it move through fetching rather than see it finish in one tick.
# Tests pass 0 to skip the wait.
REPLAY_DELAY_SECONDS = 0.25


def _host_only(host_header: str) -> str:
    # Drop a trailing :port. An IPv6 literal wraps its colons in brackets, so
    # cutting at the first colon would corrupt it.
    if host_header.startswith("["):
        return host_header[: host_header.index("]") + 1]
    return host_header.split(":")[0]


def _replay_response(record: dict[str, Any]) -> httpx.Response:
    # The fetcher streams bodies with aiter_raw, which refuses a materialized
    # body, so every response goes out as a fresh single chunk stream.
    if "body_b64" in record:
        body = base64.b64decode(record["body_b64"])
    else:
        body = record["body"].encode("utf-8")

    async def chunks() -> AsyncIterator[bytes]:
        yield body

    return httpx.Response(record["status"], headers=record["headers"], content=chunks())


def _load_records(corpus_dir: str | Path) -> list[dict[str, Any]]:
    # Every .json file in the directory holds a list of records. Read them in
    # name order so the corpus is one predictable pile no matter how it is split
    # across files.
    directory = Path(corpus_dir)
    records: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        records.extend(json.loads(path.read_text(encoding="utf-8")))
    if not records:
        raise ValueError(f"no replay records found in {directory}")
    return records


class _CorpusReplay:
    """Plays a recorded crawl back through a mock transport, keyed on the Host
    header plus the path because wire requests carry IP literals in the URL.

    A request the recording never saw raises, so a corpus too thin for the crawl
    it drives fails loudly instead of serving a silent 404. A path fetched more
    times than it was recorded serves its last recording again rather than
    raising: the probe and the crawl each build a fresh instance, and a repeat
    fetch inside a live walkthrough must not fail the run.
    """

    def __init__(self, records: list[dict[str, Any]], delay: float) -> None:
        self._delay = delay
        self._queues: dict[str, list[dict[str, Any]]] = {}
        for record in records:
            self._queues.setdefault(record["host"] + record["path"], []).append(record)
        self._served: dict[str, int] = {}

    async def _handler(self, request: httpx.Request) -> httpx.Response:
        if self._delay:
            await asyncio.sleep(self._delay)
        key = _host_only(request.headers["host"]) + request.url.raw_path.decode()
        queue = self._queues.get(key)
        if queue is None:
            raise AssertionError(f"request not in the recording: {key}")
        index = self._served.get(key, 0)
        if index >= len(queue):
            # Past what was recorded for this path, so hand back the last
            # recording again instead of failing the run.
            return _replay_response(queue[-1])
        self._served[key] = index + 1
        return _replay_response(queue[index])

    def fetcher(self, limits: CrawlLimits) -> Fetcher:
        async def resolver(host: str, port: int) -> list[str]:
            return ["203.0.113.1"]

        return Fetcher(
            limits,
            resolver=resolver,
            address_policy=lambda ip: True,
            transport=httpx.MockTransport(self._handler),
        )


def load_replay_fetcher(
    corpus_dir: str | Path, limits: CrawlLimits, *, delay: float = REPLAY_DELAY_SECONDS
) -> Fetcher:
    """Load the recorded corpus and return a `Fetcher` that answers from it.

    Each call reads the corpus fresh and builds an independent playback, so the
    probe and the crawl never share served state. `delay` is the pause before
    each response, defaulting to `REPLAY_DELAY_SECONDS` so a replayed crawl is
    visibly in flight.
    """
    replay = _CorpusReplay(_load_records(corpus_dir), delay)
    return replay.fetcher(limits)
