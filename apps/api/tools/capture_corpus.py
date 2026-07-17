"""Record a live crawl into a replayable corpus fixture.

Two modes, both writing under tests/fixtures/corpus/:

    uv run python tools/capture_corpus.py capture https://example.com example-com
    uv run python tools/capture_corpus.py replay example-com

capture crawls the real site through a recording transport, writes every wire
exchange to <site>.json, then replays that recording offline to write the
golden <site>.llms.txt. replay only redoes the second half, for after a fixture
edit by hand. Producing the golden through replay either way keeps fixture and
golden consistent by construction.

Records are keyed on the Host header plus the request path, in request order,
because wire requests carry IP literals in the URL. Only the response headers
the fetcher reads are kept, so fixtures carry site content and nothing about
how or when they were captured. Capture from the site root: the replay tests
rebuild the root URL from the first record's scheme and host.

The replay machinery and the page cap live in tests/support.py, shared with
the corpus tests, so a capture and its replays always agree on what the
recording holds.
"""
import argparse
import asyncio
import base64
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from llmstxt_core.fetch import CrawlLimits, Fetcher  # noqa: E402
from llmstxt_core.pipeline import OfflineResult, generate_offline  # noqa: E402
from support import CORPUS_PAGE_CAP, CorpusReplay, host_only, replay_response  # noqa: E402

CORPUS_DIR = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "corpus"
_KEPT_HEADERS = ("content-type", "content-encoding", "location")


class _RecordingTransport(httpx.AsyncBaseTransport):
    """Forwards to the real network and appends each exchange to records.

    The response handed back is rebuilt from the record, so the capture crawl
    sees exactly what a replay will see. Bodies are read under a byte cap: the
    fetcher never keeps more than its own cap, so a response past it cannot
    become a faithful fixture and the capture aborts instead of buffering it.
    """

    def __init__(self, body_cap: int) -> None:
        self._inner = httpx.AsyncHTTPTransport()
        self._body_cap = body_cap
        self.records: list[dict] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._inner.handle_async_request(request)
        raw = bytearray()
        async for chunk in response.stream:
            raw.extend(chunk)
            if len(raw) > self._body_cap:
                await response.aclose()
                raise SystemExit(f"{request.url} body passed {self._body_cap} bytes, capture aborted")
        await response.aclose()
        record: dict = {
            "scheme": request.url.scheme,
            "host": host_only(request.headers["host"]),
            "path": request.url.raw_path.decode(),
            "status": response.status_code,
            "headers": {k: response.headers[k] for k in _KEPT_HEADERS if k in response.headers},
        }
        body = bytes(raw)
        try:
            record["body"] = body.decode("utf-8")
        except UnicodeDecodeError:
            record["body_b64"] = base64.b64encode(body).decode("ascii")
        self.records.append(record)
        return replay_response(record)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _report(label: str, result: OfflineResult) -> None:
    counters = result.counters
    print(
        f"{label}: {result.outcome}, discovered {counters['discovered']}, "
        f"attempted {counters['attempted']}, fetched {counters['fetched']}, kept {counters['kept']}, "
        f"truncated {counters['truncated']}"
    )


async def _write_golden(site: str, records: list[dict]) -> None:
    root = f"{records[0]['scheme']}://{records[0]['host']}/"
    limits = CrawlLimits(politeness_delay=0, page_cap=CORPUS_PAGE_CAP)
    replay = CorpusReplay(records)
    result = await generate_offline(root, limits, fetcher=replay.fetcher(limits))
    _report("replay", result)
    if result.outcome not in ("succeeded", "succeeded_degraded"):
        raise SystemExit(f"replay did not produce a file: {result.outcome}")
    # Explicit UTF-8 bytes, so the golden is identical on every platform and
    # the byte equality test means what it says.
    (CORPUS_DIR / f"{site}.llms.txt").write_bytes(result.text.encode("utf-8"))


async def _capture(url: str, site: str) -> None:
    limits = CrawlLimits(page_cap=CORPUS_PAGE_CAP)
    transport = _RecordingTransport(limits.body_cap)
    result = await generate_offline(url, limits, fetcher=Fetcher(limits, transport=transport))
    _report("capture", result)
    if result.outcome not in ("succeeded", "succeeded_degraded"):
        raise SystemExit(f"capture did not produce a file: {result.outcome}")
    CORPUS_DIR.mkdir(parents=True, exist_ok=True)
    body = json.dumps(transport.records, indent=1) + "\n"
    (CORPUS_DIR / f"{site}.json").write_bytes(body.encode("utf-8"))
    await _write_golden(site, transport.records)


async def _replay(site: str) -> None:
    records = json.loads((CORPUS_DIR / f"{site}.json").read_text(encoding="utf-8"))
    await _write_golden(site, records)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("capture", help="crawl a live site and write fixture plus golden")
    capture.add_argument("url", help="site root, e.g. https://example.com")
    capture.add_argument("site", help="fixture name, e.g. example-com")
    replay = commands.add_parser("replay", help="regenerate the golden from the stored fixture")
    replay.add_argument("site")
    args = parser.parse_args(argv)
    if args.command == "capture":
        parsed = httpx.URL(args.url)
        if parsed.path not in ("", "/"):
            print("capture from the site root, not a subpath", file=sys.stderr)
            return 2
        asyncio.run(_capture(args.url, args.site))
    else:
        asyncio.run(_replay(args.site))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
