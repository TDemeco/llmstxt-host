import asyncio
import gzip
import ipaddress
import os
import socket
import ssl
import time
import zlib

import brotli
import httpx
import pytest
import trustme
import zstandard

from llmstxt_core.fetch import (
    DEFAULT_ALLOWED_PORTS,
    CrawlLimits,
    FetchedResponse,
    Fetcher,
    FetchFailure,
    ProbeResult,
    _decode_body,
    bounded_inflate,
    address_allowed,
)
from loopback import LoopbackServer, Route


def loopback_fetcher(server: LoopbackServer, limits: CrawlLimits | None = None, **kwargs) -> Fetcher:
    async def resolver(host: str, port: int) -> list[str]:
        return ["127.0.0.1"]

    kwargs.setdefault("resolver", resolver)
    kwargs.setdefault("address_policy", lambda ip: True)
    kwargs.setdefault("allowed_ports", frozenset({server.port}))
    return Fetcher(limits or CrawlLimits(politeness_delay=0), **kwargs)


async def identity_resolver(host: str, port: int) -> list[str]:
    return [host]


# --- address policy (default-deny regression pins) ---

@pytest.mark.parametrize(
    ("literal", "allowed"),
    [
        ("100.64.0.1", False),          # CGNAT, the range the flag list passed
        ("64:ff9b::7f00:1", False),     # NAT64 well-known prefix, is_global lies
        ("::7f00:1", False),            # IPv4-compatible ::/96 embedding 127.0.0.1
        ("::0a00:1", False),            # IPv4-compatible ::/96 embedding 10.0.0.1
        ("::ffff:8.8.8.8", True),       # IPv4-mapped public address stays allowed
        ("100.100.100.200", False),     # MagicDNS / metadata literal
        ("169.254.169.254", False),     # cloud metadata
        ("::ffff:127.0.0.1", False),    # IPv4-mapped loopback
        ("224.0.0.1", False),           # IPv4 multicast, is_global True on 3.13
        ("239.255.255.250", False),     # SSDP multicast literal
        ("ff02::1", False),             # IPv6 link-local multicast
        ("10.0.0.5", False),
        ("127.0.0.1", False),
        ("::1", False),
        ("93.184.216.34", True),
        ("2606:2800:21f:cb07:6820:80da:af6b:8b2c", True),
    ],
)
def test_address_policy(literal, allowed):
    assert address_allowed(ipaddress.ip_address(literal)) is allowed


# --- resolve, validate, connect-by-IP ---

async def test_one_resolution_per_hop_connects_to_first_answer():
    # This is the rebinding case: the resolver flips its answer after the
    # first call. If any second resolution happened, the connection would
    # miss the loopback server entirely.
    calls: list[str] = []
    answers = [["127.0.0.1"], ["10.0.0.1"]]

    async def resolver(host: str, port: int) -> list[str]:
        calls.append(host)
        return answers[min(len(calls), 2) - 1]

    async with LoopbackServer() as server:
        fetcher = loopback_fetcher(server, resolver=resolver)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert calls == ["site.test"]
    assert len(server.exchanges) == 1


async def test_mixed_record_set_refused_without_connecting():
    async def resolver(host: str, port: int) -> list[str]:
        return ["93.184.216.34", "10.0.0.1"]

    fetcher = Fetcher(CrawlLimits(politeness_delay=0), resolver=resolver)
    outcome = await fetcher.fetch("http://site.test/")
    await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "blocked"
    assert fetcher.attempts == 0


async def test_public_name_resolving_to_blocked_address_refused():
    async def resolver(host: str, port: int) -> list[str]:
        return ["169.254.169.254"]

    fetcher = Fetcher(CrawlLimits(politeness_delay=0), resolver=resolver)
    outcome = await fetcher.fetch("http://innocent-looking.test/")
    await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "blocked"
    assert fetcher.attempts == 0


async def test_blocked_ip_literals_refused():
    fetcher = Fetcher(CrawlLimits(politeness_delay=0), resolver=identity_resolver)
    for literal in ("100.64.0.1", "[64:ff9b::7f00:1]"):
        outcome = await fetcher.fetch(f"http://{literal}/")
        assert isinstance(outcome, FetchFailure) and outcome.kind == "blocked"
    await fetcher.aclose()
    assert fetcher.attempts == 0


@pytest.mark.parametrize("entry", ["fetch", "probe"])
async def test_redirect_hop_resolving_private_refused_at_that_hop(entry):
    # fetch and probe share the same walk, so both must refuse a redirect that
    # lands on a private address at exactly that hop.
    async with LoopbackServer(
        routes={"/a": Route(status=301, headers={"location": "http://internal.test/"})}
    ) as server:
        table = {"site.test": ["127.0.0.1"], "internal.test": ["10.0.0.5"]}

        async def resolver(host: str, port: int) -> list[str]:
            return table[host]

        fetcher = loopback_fetcher(
            server,
            resolver=resolver,
            address_policy=lambda ip: str(ip) == "127.0.0.1",
            allowed_ports=frozenset({server.port, 80}),
        )
        outcome = await getattr(fetcher, entry)(f"http://site.test:{server.port}/a")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "blocked"
    assert outcome.redirect_chain == [f"http://site.test:{server.port}/a"]
    assert len(server.exchanges) == 1


# --- scheme/port allowlist ---

async def test_scheme_and_port_allowlist():
    fetcher = Fetcher(CrawlLimits(politeness_delay=0), resolver=identity_resolver)
    for url in ("ftp://site.test/", "http://site.test:8080/", "gopher://site.test/"):
        outcome = await fetcher.fetch(url)
        assert isinstance(outcome, FetchFailure) and outcome.kind == "blocked"
    await fetcher.aclose()
    assert fetcher.attempts == 0
    assert DEFAULT_ALLOWED_PORTS == frozenset({80, 443})


# --- Host header and logical/wire split ---

async def test_original_host_header_reaches_the_server():
    async with LoopbackServer() as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert server.exchanges[0].headers["host"] == f"site.test:{server.port}"


async def test_relative_location_resolves_against_logical_url():
    # The wire-URL failure mode: joining a relative Location against the
    # IP-swapped response URL loses the hostname and poisons every later hop.
    async with LoopbackServer(
        routes={"/a": Route(status=302, headers={"location": "/b"}), "/b": Route()}
    ) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/a")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert outcome.url == f"http://site.test:{server.port}/b"
    assert outcome.redirect_chain == [f"http://site.test:{server.port}/a"]
    assert [e.target for e in server.exchanges] == ["/a", "/b"]
    assert all(e.headers["host"] == f"site.test:{server.port}" for e in server.exchanges)


# --- TLS: certificate checked against the logical hostname ---

async def test_certificate_verified_against_logical_hostname():
    ca = trustme.CA()
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("site.test").configure_cert(server_ctx)
    client_ctx = ssl.create_default_context()
    ca.configure_trust(client_ctx)
    async with LoopbackServer(ssl_context=server_ctx) as server:
        fetcher = loopback_fetcher(server, verify=client_ctx)
        good = await fetcher.fetch(f"https://site.test:{server.port}/")
        bad = await fetcher.fetch(f"https://wrong.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(good, FetchedResponse) and good.status == 200
    assert isinstance(bad, FetchFailure) and bad.kind == "transport"
    assert "certif" in bad.detail.lower()


# --- proxy environment provably ignored ---

async def test_environment_proxy_never_contacted(monkeypatch):
    async with LoopbackServer() as proxy, LoopbackServer() as server:
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy.port}")
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy.port}")
        monkeypatch.setenv("ALL_PROXY", f"http://127.0.0.1:{proxy.port}")
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert proxy.exchanges == []
    assert len(server.exchanges) == 1


# --- body cap ---

async def test_oversized_uncompressed_body_is_truncated_and_kept():
    # A giant docs page like the ECMAScript or HTML spec blows past the cap,
    # but its title, meta, and top headings all live near the top. Keep the
    # first cap bytes rather than dropping the page, and stop reading there.
    body_cap = 10_000
    big = b"x" * (32 * 1024 * 1024)
    async with LoopbackServer(routes={"/": Route(body=big)}) as server:
        fetcher = loopback_fetcher(server, CrawlLimits(politeness_delay=0, body_cap=body_cap))
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert outcome.truncated is True
    assert len(outcome.content) == body_cap
    assert server.bytes_sent < len(big)  # the early break still holds
    assert fetcher.attempts == 1


async def test_under_cap_uncompressed_body_is_not_truncated():
    body = b"<html><body><p>small</p></body></html>"
    async with LoopbackServer(routes={"/": Route(body=body)}) as server:
        fetcher = loopback_fetcher(server, CrawlLimits(politeness_delay=0, body_cap=10_000))
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert outcome.truncated is False
    assert outcome.content == body


# --- retry ---

async def test_retry_after_5xx_rewaits_politeness_and_succeeds():
    delay = 0.15
    async with LoopbackServer(routes={"/": [Route(status=500), Route()]}) as server:
        fetcher = loopback_fetcher(server, CrawlLimits(politeness_delay=delay))
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse) and outcome.status == 200
    assert len(server.exchanges) == 2
    assert server.exchanges[1].at - server.exchanges[0].at >= delay
    assert fetcher.attempts == 2


async def test_second_5xx_is_the_final_answer():
    async with LoopbackServer(routes={"/": Route(status=503)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse) and outcome.status == 503
    assert fetcher.attempts == 2


# --- redirect mechanics ---

def _redirect_routes(count: int) -> dict[str, Route]:
    routes: dict[str, Route] = {}
    for i in range(count):
        routes[f"/r{i}"] = Route(status=301, headers={"location": f"/r{i + 1}"})
    routes[f"/r{count}"] = Route()
    return routes


async def test_redirect_hop_boundary_five_ok_six_fails():
    async with LoopbackServer(routes=_redirect_routes(5)) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/r0")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert len(outcome.redirect_chain) == 5

    async with LoopbackServer(routes=_redirect_routes(6)) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/r0")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "redirect"


async def test_redirect_without_location_is_a_fetch_error():
    async with LoopbackServer(routes={"/": Route(status=301)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "redirect"


async def test_fragment_in_location_is_dropped():
    async with LoopbackServer(
        routes={"/a": Route(status=302, headers={"location": "/b#frag"}), "/b": Route()}
    ) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/a")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert outcome.url == f"http://site.test:{server.port}/b"


async def test_allow_url_vetoes_a_redirect_hop():
    async with LoopbackServer(
        routes={"/a": Route(status=302, headers={"location": "/b"}), "/b": Route()}
    ) as server:

        async def allow(url: str) -> bool:
            return not url.endswith("/b")

        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/a", allow_url=allow)
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "disallowed"
    assert [e.target for e in server.exchanges] == ["/a"]


# --- caps and metadata ---

async def test_attempt_cap_refuses_new_requests():
    async with LoopbackServer() as server:
        fetcher = loopback_fetcher(server, CrawlLimits(politeness_delay=0, attempt_cap=1))
        first = await fetcher.fetch(f"http://site.test:{server.port}/")
        second = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(first, FetchedResponse)
    assert isinstance(second, FetchFailure) and second.kind == "attempt_cap"


@pytest.mark.parametrize("entry", ["fetch", "probe"])
async def test_deadline_refuses_new_requests(entry):
    # An expired deadline refuses the first request through either entry, before
    # any attempt is counted.
    async with LoopbackServer() as server:
        fetcher = loopback_fetcher(server, CrawlLimits(politeness_delay=0, crawl_deadline=0))
        outcome = await getattr(fetcher, entry)(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "deadline"
    assert fetcher.attempts == 0


async def test_etag_and_last_modified_captured():
    headers = {"etag": '"v1"', "last-modified": "Wed, 01 Jan 2025 00:00:00 GMT"}
    async with LoopbackServer(routes={"/": Route(headers=headers)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert outcome.etag == '"v1"'
    assert outcome.last_modified == "Wed, 01 Jan 2025 00:00:00 GMT"


# --- deadline bounds the whole wire round, not just DNS ---

async def test_deadline_bounds_a_trickling_response():
    # The server dribbles each chunk behind a delay. The crawl deadline is
    # tiny and the read timeout generous. httpx's per-read timeout never
    # fires, so only the crawl deadline can end this, and it must, promptly.
    body = b"x" * (64 * 1024)
    async with LoopbackServer(routes={"/": Route(body=body, chunk_delay=0.1)}) as server:
        limits = CrawlLimits(politeness_delay=0, crawl_deadline=0.3, read_timeout=30)
        fetcher = loopback_fetcher(server, limits)
        start = time.monotonic()
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        elapsed = time.monotonic() - start
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "deadline"
    assert elapsed < 2.0  # unbounded this dribbles for ~6s, the deadline caps it


# --- content-encoding decode is bounded and honors the decoded body cap ---

async def test_gzip_body_over_decoded_cap_aborts():
    # A server may ignore Accept-Encoding: identity and gzip anyway. The wire
    # body compresses to well under the cap, so counting raw bytes alone would
    # never trip it. Only bounding the DECODED size aborts, which is the point.
    body_cap = 10_000
    raw = b"a" * (1024 * 1024)
    gz = gzip.compress(raw)
    assert len(gz) < body_cap < len(raw)  # the whole wire body fits under the cap
    headers = {"content-encoding": "gzip", "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=gz)}) as server:
        fetcher = loopback_fetcher(server, CrawlLimits(politeness_delay=0, body_cap=body_cap))
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "body_cap"


async def test_compressed_body_over_raw_cap_aborts():
    # An incompressible blob keeps the gzip wire body larger than the raw cap,
    # so the accumulation loop trips before any decode. A compressed body that
    # blows the raw cap is the bomb or misbehaving case, dropped not truncated.
    body_cap = 100
    gz = gzip.compress(os.urandom(10_000))
    assert len(gz) > body_cap
    headers = {"content-encoding": "gzip", "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=gz)}) as server:
        fetcher = loopback_fetcher(server, CrawlLimits(politeness_delay=0, body_cap=body_cap))
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "body_cap"


async def test_small_gzip_body_decodes_to_text():
    original = b"<html><body><p>hello gzip world</p></body></html>"
    gz = gzip.compress(original)
    headers = {"content-encoding": "gzip", "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=gz)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert outcome.content == original
    assert "hello gzip world" in outcome.text


@pytest.mark.parametrize(
    "compress",
    [
        zlib.compress,  # zlib-wrapped deflate, taken by the auto-header path
        lambda data: (lambda c: c.compress(data) + c.flush())(zlib.compressobj(wbits=-15)),  # raw deflate
    ],
)
async def test_deflate_body_decodes_to_text(compress):
    original = b"<html><body><p>hello deflate world</p></body></html>"
    headers = {"content-encoding": "deflate", "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=compress(original))}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert outcome.content == original
    assert "hello deflate world" in outcome.text


async def test_corrupt_gzip_body_is_transport():
    headers = {"content-encoding": "gzip", "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=b"not really gzip")}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "transport"


async def test_truncated_gzip_body_is_transport():
    # A gzip body cut short decodes cleanly up to the break but never reaches
    # its final block. Content-Length matches what was sent, so the size checks
    # pass and only the missing end-of-stream marker gives it away. That is a
    # transient transport fault, not a valid short page, so it fails.
    original = b"repeat this line so the body has some length\n" * 400
    gz = gzip.compress(original)
    half = gz[: len(gz) // 2]
    headers = {"content-encoding": "gzip", "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=half)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "transport"
    assert "corrupt" in outcome.detail.lower()
    assert len(server.exchanges) == 2  # a transport fault retries once


async def test_truncated_raw_deflate_body_is_transport():
    # Raw deflate carries no header and here it is cut in half, so it decodes
    # cleanly up to the break but never reaches its final block. Same missing
    # end-of-stream marker as a truncated gzip, same transient transport fault.
    original = b"repeat this line so the body has some length\n" * 400
    obj = zlib.compressobj(wbits=-15)
    full = obj.compress(original) + obj.flush()
    half = full[: len(full) // 2]
    headers = {"content-encoding": "deflate", "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=half)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "transport"
    assert len(server.exchanges) == 2  # a transport fault retries once


async def test_multi_member_gzip_body_concatenates_all_members():
    # Some proxies emit a gzip body as several members glued end to end, which
    # is valid per RFC 1952. Every member must decode, not just the first.
    body = gzip.compress(b"first half ") + gzip.compress(b"second half")
    headers = {"content-encoding": "gzip", "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=body)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert outcome.content == b"first half second half"


async def test_trailing_junk_after_gzip_stream_is_ignored():
    # Bytes past a complete gzip stream that are not another member are junk we
    # drop, the way browsers and curl do, so the page still decodes and succeeds.
    original = b"<html><body><p>hello gzip world</p></body></html>"
    body = gzip.compress(original) + b"\x00\x00\x00"
    headers = {"content-encoding": "gzip", "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=body)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert outcome.content == original


def test_truncated_zlib_first_member_is_transport():
    # A zlib stream that decodes cleanly for a stretch then runs out before its
    # final block. The header pass decompresses it without error, so the old
    # fallback wrongly re-read it as raw deflate and returned a partial success.
    # A truncated first member must surface as a broken stream, kind transport.
    body = bytes.fromhex("785e00a1ff5e00") + b"A" * 92 + b"\x01\x00\x00\xff\xff"
    outcome = _decode_body("http://site.test/", "deflate", body, cap=1_000_000)
    assert isinstance(outcome, FetchFailure) and outcome.kind == "transport"


def test_raw_deflate_followed_by_gzip_returns_only_deflate():
    # Member continuation is gated to gzip streams. A raw deflate body decodes
    # to its own content, and a gzip member glued behind it is junk by the gate,
    # not a second member, so only the deflate bytes come back.
    obj = zlib.compressobj(wbits=-15)
    body = obj.compress(b"12345") + obj.flush() + gzip.compress(b"")
    assert bounded_inflate(body, cap=5) == b"12345"


def test_gzip_member_count_cap_keeps_first_members():
    # Many gzip members glued end to end. Past the count cap the rest is trailing
    # junk we stop reading, so a body of 65 members decodes to the first 64.
    body = b"".join(gzip.compress(b"ab") for _ in range(65))
    assert bounded_inflate(body, cap=1_000_000) == b"ab" * 64


async def test_trailing_bytes_with_gzip_magic_after_stream_are_ignored():
    # Bytes past a complete gzip stream that start with the magic but are not a
    # valid member cannot be told apart from a truncated fragment. The first
    # member is whole data, so keep it and drop the rest, and the fetch succeeds.
    original = b"<html><body><p>hello gzip world</p></body></html>"
    body = gzip.compress(original) + b"\x1f\x8b" + b"\x00" * 20
    headers = {"content-encoding": "gzip", "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=body)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert outcome.content == original


async def test_brotli_force_send_decodes_to_text():
    # A server may send brotli anyway despite our Accept-Encoding: identity. We
    # never advertise it, but we decode it rather than report a healthy page
    # unreachable, the same way gzip and deflate are decoded when sent anyway.
    original = "<html><body><p>hello brotli café</p></body></html>".encode()
    headers = {"content-encoding": "br", "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=brotli.compress(original))}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert outcome.content == original
    assert "hello brotli café" in outcome.text


async def test_zstd_force_send_decodes_to_text():
    original = "<html><body><p>hello zstd café</p></body></html>".encode()
    compressed = zstandard.ZstdCompressor().compress(original)
    headers = {"content-encoding": "zstd", "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=compressed)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert outcome.content == original
    assert "hello zstd café" in outcome.text


async def test_brotli_body_over_decoded_cap_aborts():
    # A brotli bomb: a tiny wire body that inflates far past the cap. The raw
    # bytes fit under the cap, so only bounding the DECODED size aborts, which is
    # the point of decoding through a bounded decoder.
    body_cap = 10_000
    bomb = brotli.compress(b"\x00" * (40 * 1024 * 1024))
    assert len(bomb) < body_cap
    headers = {"content-encoding": "br", "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=bomb)}) as server:
        fetcher = loopback_fetcher(server, CrawlLimits(politeness_delay=0, body_cap=body_cap))
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "body_cap"


async def test_corrupt_brotli_body_is_transport():
    # A brotli body cut short decodes cleanly up to the break but never reaches
    # its final block, so it surfaces as a broken stream, a transient transport
    # fault that retries once, not a valid short page.
    full = brotli.compress(b"repeat this line so the body has some length\n" * 400)
    half = full[: len(full) // 2]
    headers = {"content-encoding": "br", "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=half)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "transport"
    assert "corrupt" in outcome.detail.lower()
    assert len(server.exchanges) == 2


async def test_zstd_body_over_decoded_cap_aborts():
    # The zstd counterpart of the brotli bomb: a tiny wire body that expands far
    # past the cap. The raw bytes fit under the cap, so only bounding the DECODED
    # size aborts, which is what keeps the memory bound for each fetch honest.
    body_cap = 10_000
    bomb = zstandard.ZstdCompressor().compress(b"\x00" * (40 * 1024 * 1024))
    assert len(bomb) < body_cap
    headers = {"content-encoding": "zstd", "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=bomb)}) as server:
        fetcher = loopback_fetcher(server, CrawlLimits(politeness_delay=0, body_cap=body_cap))
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "body_cap"


async def test_corrupt_zstd_body_is_transport():
    # A zstd frame cut short decodes cleanly up to the break but never reaches its
    # final block. Unlike gzip and brotli it reads back with no error, so the
    # decoder checks the frame actually closed and surfaces the truncation as a
    # transient transport fault that retries once, not a valid short page.
    full = zstandard.ZstdCompressor().compress(b"repeat this line so the body has some length\n" * 400)
    half = full[: len(full) // 2]
    headers = {"content-encoding": "zstd", "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=half)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "transport"
    assert "corrupt" in outcome.detail.lower()
    assert len(server.exchanges) == 2


@pytest.mark.parametrize("encoding", ["compress", "gzip, gzip"])
async def test_unsupported_content_encoding_is_refused(encoding):
    # A token we do not decode (Unix compress) and a comma list like "gzip, gzip"
    # are both refused by name rather than handed to an external decoder or
    # unwrapped layer by layer.
    headers = {"content-encoding": encoding, "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=b"whatever")}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "encoding"
    assert encoding in outcome.detail
    assert fetcher.attempts == 1


async def test_content_holds_raw_bytes_and_text_the_decoded_string():
    # An identity response: content is the exact wire body, text is its decode.
    body = b"<html><body><p>caf\xc3\xa9</p></body></html>"
    headers = {"content-type": "text/html; charset=utf-8"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=body)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert outcome.content == body
    assert "café" in outcome.text


# --- userinfo in the URL is refused, on the first URL and on a redirect ---

async def test_userinfo_in_initial_url_is_blocked():
    fetcher = Fetcher(CrawlLimits(politeness_delay=0), resolver=identity_resolver)
    outcome = await fetcher.fetch("http://user@evil.test/")
    await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "blocked"
    assert "userinfo" in outcome.detail
    assert fetcher.attempts == 0


async def test_redirect_location_with_userinfo_is_blocked():
    # The port is allowed and the address passes policy, so only the userinfo
    # can block this hop. Asserting the detail pins that reason.
    async with LoopbackServer(
        routes={"/a": Route(status=302, headers={"location": "http://user@site.test/"})}
    ) as server:
        fetcher = loopback_fetcher(server, allowed_ports=frozenset({server.port, 80}))
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/a")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "blocked"
    assert "userinfo" in outcome.detail
    assert len(server.exchanges) == 1


# --- malformed charset falls back instead of crashing ---

async def test_malformed_charset_falls_back_to_utf8():
    headers = {"content-type": "text/html; charset=not-a-codec"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=b"<p>hi</p>")}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert "hi" in outcome.text


# --- charset sniffing when the HTTP header omits one ---

async def test_meta_charset_used_when_header_omits_charset():
    # A header of text/html with no charset plus a windows-1252 body declaring
    # its own charset in a meta tag. Decoding as UTF-8 would mangle the é, so the
    # meta declaration must be consulted.
    body = '<html><head><meta charset="windows-1252"><title>café</title></head><body>x</body></html>'.encode(
        "windows-1252"
    )
    headers = {"content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=body)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert "café" in outcome.text


async def test_http_charset_wins_over_meta():
    # The header names UTF-8 and the body is UTF-8, but a meta tag claims
    # windows-1252. The HTTP charset outranks the meta, so the é stays intact.
    body = '<html><head><meta charset="windows-1252"><title>café</title></head></html>'.encode()
    headers = {"content-type": "text/html; charset=utf-8"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=body)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert "café" in outcome.text
    assert "Ã©" not in outcome.text  # the windows-1252 misread never happened


async def test_invalid_http_charset_falls_through_to_meta():
    # A bogus HTTP charset does not fail the fetch and does not swallow the meta
    # tag: the decode falls through to the valid windows-1252 the body declares.
    body = '<html><head><meta charset="windows-1252"><title>café</title></head></html>'.encode("windows-1252")
    headers = {"content-type": "text/html; charset=not-a-codec"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=body)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert "café" in outcome.text


async def test_undecodable_http_charset_falls_back_to_utf8():
    # "undefined" is a registered codec name, so codecs.lookup accepts it, but
    # decoding through it raises UnicodeError even with errors="replace". A
    # sloppy origin can leak a JS undefined into the header, so the decode must
    # fall through to UTF-8 rather than let that exception crash the fetch.
    headers = {"content-type": "text/html; charset=undefined"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=b"<p>hi</p>")}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert "hi" in outcome.text


async def test_undecodable_meta_charset_falls_back_to_utf8():
    # The meta path has the same trap: a <meta charset="undefined"> looks up but
    # cannot decode, so the sniff must fall through to UTF-8 instead of raising.
    body = b'<html><head><meta charset="undefined"><title>x</title></head><body><p>hi</p></body></html>'
    headers = {"content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=body)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert "hi" in outcome.text


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
async def test_bom_decodes_regardless_of_header(encoding):
    # A byte-order mark names the encoding outright and outranks a wrong header.
    # Both bodies carry a BOM, and the header lies with a mismatched charset, so
    # only honoring the BOM keeps the é intact and drops the mark from the text.
    body = "<title>café</title>".encode(encoding)
    headers = {"content-type": "text/html; charset=iso-8859-1"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=body)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert "café" in outcome.text
    assert "\ufeff" not in outcome.text  # the BOM is stripped, not carried into the text


# --- shared client jar must not leak cookies across logical hosts on one IP ---

async def test_no_cookie_leak_between_hosts_sharing_an_ip():
    # Two logical hosts resolve to the same loopback address. Host A sets a
    # cookie. Host B must not send it back, or one shared jar would cross
    # origins that only happen to share a wire IP.
    routes = {"/a": Route(headers={"set-cookie": "sid=secret; Path=/"}), "/b": Route()}
    async with LoopbackServer(routes=routes) as server:
        fetcher = loopback_fetcher(server)
        await fetcher.fetch(f"http://a.test:{server.port}/a")
        await fetcher.fetch(f"http://b.test:{server.port}/b")
        await fetcher.aclose()
    b_exchange = next(e for e in server.exchanges if e.target == "/b")
    assert "cookie" not in b_exchange.headers


# --- port 0 is a real wire port, never coerced to the scheme default ---

async def test_port_zero_is_blocked_without_connecting():
    fetcher = Fetcher(CrawlLimits(politeness_delay=0), resolver=identity_resolver)
    outcome = await fetcher.fetch("http://site.test:0/")
    await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "blocked"
    assert fetcher.attempts == 0


async def test_redirect_to_port_zero_is_blocked():
    async with LoopbackServer(
        routes={"/a": Route(status=302, headers={"location": "http://site.test:0/"})}
    ) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/a")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "blocked"
    assert len(server.exchanges) == 1


# --- IDN hosts carry the punycode authority to DNS and the Host header ---

async def test_idn_host_uses_punycode_authority():
    seen: list[str] = []

    async def resolver(host: str, port: int) -> list[str]:
        seen.append(host)
        return ["127.0.0.1"]

    async with LoopbackServer() as server:
        fetcher = loopback_fetcher(server, resolver=resolver)
        outcome = await fetcher.fetch(f"http://täst.de:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert seen == ["xn--tst-qla.de"]
    assert server.exchanges[0].headers["host"] == f"xn--tst-qla.de:{server.port}"


# --- the crawl deadline governs DNS, and a timeout there is deadline ---

async def test_expired_deadline_during_dns_is_deadline_not_transport():
    async def slow_resolver(host: str, port: int) -> list[str]:
        await asyncio.sleep(1.0)
        return ["127.0.0.1"]

    fetcher = Fetcher(CrawlLimits(politeness_delay=0, crawl_deadline=0.05), resolver=slow_resolver)
    outcome = await fetcher.fetch("http://site.test/")
    await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "deadline"
    assert fetcher.attempts == 0


# --- DNS classification splits by errno: a name that does not resolve is
#     nxdomain and final, a transient resolver fault stays transport ---

async def test_nonexistent_name_is_nxdomain_and_not_retried():
    calls = 0

    async def resolver(host: str, port: int) -> list[str]:
        nonlocal calls
        calls += 1
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    fetcher = Fetcher(CrawlLimits(politeness_delay=0), resolver=resolver)
    outcome = await fetcher.fetch("http://does-not-exist.test/")
    await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "nxdomain"
    # A name that does not resolve will not resolve a second later, so the round
    # is not retried.
    assert calls == 1
    assert fetcher.attempts == 0


async def test_empty_resolver_answer_is_nxdomain():
    async def resolver(host: str, port: int) -> list[str]:
        return []

    fetcher = Fetcher(CrawlLimits(politeness_delay=0), resolver=resolver)
    outcome = await fetcher.fetch("http://no-records.test/")
    await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "nxdomain"
    assert fetcher.attempts == 0


async def test_transient_resolver_failure_stays_transport_and_retries():
    # EAI_AGAIN is the resolver asking us to try again, a transient fault, so it
    # keeps the transport classification and its one retry.
    calls = 0

    async def resolver(host: str, port: int) -> list[str]:
        nonlocal calls
        calls += 1
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

    fetcher = Fetcher(CrawlLimits(politeness_delay=0), resolver=resolver)
    outcome = await fetcher.fetch("http://flaky-dns.test/")
    await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "transport"
    assert calls == 2


@pytest.mark.skipif(
    getattr(socket, "EAI_NODATA", None) is None, reason="platform does not define EAI_NODATA"
)
async def test_no_address_record_errno_is_nxdomain():
    async def resolver(host: str, port: int) -> list[str]:
        raise socket.gaierror(socket.EAI_NODATA, "No address associated with hostname")

    fetcher = Fetcher(CrawlLimits(politeness_delay=0), resolver=resolver)
    outcome = await fetcher.fetch("http://no-address.test/")
    await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "nxdomain"


async def test_unparseable_dns_record_stays_transport():
    # The name resolved, but the answer is not an address we can parse. That is
    # a different condition from a name that does not exist, so it stays
    # transport rather than nxdomain.
    async def resolver(host: str, port: int) -> list[str]:
        return ["not-an-ip-address"]

    fetcher = Fetcher(CrawlLimits(politeness_delay=0), resolver=resolver)
    outcome = await fetcher.fetch("http://weird.test/")
    await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "transport"
    assert "unparseable" in outcome.detail


# --- a 5xx reached at the attempt cap returns the response, not a cap failure ---

async def test_5xx_at_attempt_cap_returns_the_response():
    async with LoopbackServer(routes={"/": Route(status=500)}) as server:
        fetcher = loopback_fetcher(server, CrawlLimits(politeness_delay=0, attempt_cap=1))
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse) and outcome.status == 500
    assert fetcher.attempts == 1
    assert len(server.exchanges) == 1


# --- a malformed Location header is a redirect error, never retried ---

async def test_malformed_location_header_is_redirect_not_retried():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(302, headers={"location": "http://x.test:bad/"})

    fetcher = Fetcher(
        CrawlLimits(politeness_delay=0),
        resolver=identity_resolver,
        address_policy=lambda ip: True,
        transport=httpx.MockTransport(handler),
    )
    outcome = await fetcher.fetch("http://93.184.216.34/")
    await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "redirect"
    assert len(requests) == 1


# --- a transport failure retries once, then succeeds ---

async def test_transport_failure_retries_then_succeeds():
    calls = 0

    async def resolver(host: str, port: int) -> list[str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("temporary name resolution failure")
        return ["127.0.0.1"]

    async with LoopbackServer() as server:
        fetcher = loopback_fetcher(server, resolver=resolver)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse) and outcome.status == 200
    assert calls == 2
    assert fetcher.attempts == 1


# --- the connect walk moves past a dead record to a live one ---

async def test_connect_walks_past_dead_record_to_live_one():
    # The resolver brackets the live server with a dead loopback address on each
    # side, the shape a stale AAAA record ahead of a live A record produces. The
    # walk skips the first refused connect, reaches the server, and stops there
    # without touching the trailing dead record, all inside one round: one
    # resolver call, one server exchange, one attempt.
    calls = 0

    async def resolver(host: str, port: int) -> list[str]:
        nonlocal calls
        calls += 1
        return ["127.0.0.2", "127.0.0.1", "127.0.0.3"]

    async with LoopbackServer() as server:
        fetcher = loopback_fetcher(server, resolver=resolver)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert calls == 1
    assert len(server.exchanges) == 1
    assert fetcher.attempts == 1


async def test_all_records_dead_is_transport():
    # Every record refuses the connect, so the walk exhausts them and re-raises
    # the last failure as a transport fault. Nothing ever reached a server.
    async def resolver(host: str, port: int) -> list[str]:
        return ["127.0.0.2", "127.0.0.3"]

    async with LoopbackServer() as server:
        fetcher = loopback_fetcher(server, resolver=resolver)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "transport"
    assert server.exchanges == []


async def test_received_response_does_not_walk_to_next_record():
    # The first record answers, with a 500 here. That is a real response, so the
    # walk stops there and never touches the dead second record. Walking on past
    # a received status would connect to .2 and come back transport, so a 500
    # result pins that only a connect failure moves the walk forward.
    async def resolver(host: str, port: int) -> list[str]:
        return ["127.0.0.1", "127.0.0.2"]

    async with LoopbackServer(routes={"/": Route(status=500)}) as server:
        fetcher = loopback_fetcher(server, resolver=resolver)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse) and outcome.status == 500
    # The 500 is retryable, so both attempts land on the live first record and
    # neither ever reaches the dead second one.
    assert len(server.exchanges) == 2
    assert fetcher.attempts == 2


async def test_connection_drop_before_headers_retries_same_server():
    # The first exchange drops before any response headers, which is a transport
    # fault, not a connect failure, so the walk must not move to the next record.
    # The attempt is retried instead, and both attempts land on the same server.
    async def resolver(host: str, port: int) -> list[str]:
        return ["127.0.0.1", "127.0.0.2"]

    async with LoopbackServer(routes={"/": [Route(drop=True), Route()]}) as server:
        fetcher = loopback_fetcher(server, resolver=resolver)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse) and outcome.status == 200
    assert fetcher.attempts == 2
    assert len(server.exchanges) == 2
    assert all(e.target == "/" for e in server.exchanges)


async def test_certificate_failure_stops_the_walk():
    # The first record is a live TLS server whose certificate names another
    # host, so the handshake fails on the cert. A cert belongs to the logical
    # hostname, not the address, so walking to the dead second record would only
    # mask the real cause. The walk must stop and surface the certificate error.
    ca = trustme.CA()
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("other.test").configure_cert(server_ctx)
    client_ctx = ssl.create_default_context()
    ca.configure_trust(client_ctx)

    async def resolver(host: str, port: int) -> list[str]:
        return ["127.0.0.1", "127.0.0.2"]

    async with LoopbackServer(ssl_context=server_ctx) as server:
        fetcher = loopback_fetcher(server, resolver=resolver, verify=client_ctx)
        outcome = await fetcher.fetch(f"https://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "transport"
    assert "certif" in outcome.detail.lower()


async def test_unsupported_encoding_refused_without_reading_body():
    # The refusal happens at the response headers, before the body streams. The
    # server dribbles its body a chunk at a time, so once the client refuses at
    # the headers and closes, only the first chunk or two ever leaves. The bytes
    # it managed to send stay far under the whole body.
    big = b"x" * (1024 * 1024)
    headers = {"content-encoding": "compress", "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=big, chunk_delay=0.02)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "encoding"
    assert server.bytes_sent < 100_000


# --- allow_url can veto the very first URL ---

async def test_allow_url_vetoes_initial_url():
    async def deny(url: str) -> bool:
        return False

    async with LoopbackServer() as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/", allow_url=deny)
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "disallowed"
    assert fetcher.attempts == 0
    assert server.exchanges == []


# --- a redirect to a disallowed scheme is blocked on the next hop ---

async def test_redirect_to_disallowed_scheme_is_blocked():
    async with LoopbackServer(
        routes={"/a": Route(status=302, headers={"location": "ftp://site.test/"})}
    ) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/a")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "blocked"
    assert len(server.exchanges) == 1


# --- politeness spaces two separate calls to one host ---

async def test_politeness_spaces_separate_calls_to_one_host():
    delay = 0.2
    async with LoopbackServer(routes={"/a": Route(), "/b": Route()}) as server:
        fetcher = loopback_fetcher(server, CrawlLimits(politeness_delay=delay))
        await fetcher.fetch(f"http://site.test:{server.port}/a")
        await fetcher.fetch(f"http://site.test:{server.port}/b")
        await fetcher.aclose()
    assert len(server.exchanges) == 2
    assert server.exchanges[1].at - server.exchanges[0].at >= delay


async def test_politeness_wait_past_deadline_fails_without_sleeping():
    # The second call to a host would have to wait the politeness delay, but the
    # crawl deadline is shorter than that delay. Sleeping the whole delay only to
    # fail the recheck after wastes it, so the second call fails deadline at once.
    delay = 0.5
    async with LoopbackServer(routes={"/a": Route(), "/b": Route()}) as server:
        limits = CrawlLimits(politeness_delay=delay, crawl_deadline=0.2)
        fetcher = loopback_fetcher(server, limits)
        await fetcher.fetch(f"http://site.test:{server.port}/a")
        start = time.monotonic()
        second = await fetcher.fetch(f"http://site.test:{server.port}/b")
        elapsed = time.monotonic() - start
        await fetcher.aclose()
    assert isinstance(second, FetchFailure) and second.kind == "deadline"
    assert elapsed < delay  # the full politeness delay was never slept


# --- robots Crawl-delay raises the wait for a host ---

async def test_note_crawl_delay_honors_floor_ceiling_and_ignores_nonpositive():
    from llmstxt_core.fetch import CRAWL_DELAY_CEILING

    fetcher = Fetcher(CrawlLimits(politeness_delay=0.3))
    try:
        # Declared above the floor wins.
        fetcher.note_crawl_delay("a.test", 2.0)
        assert fetcher._host_delay["a.test"] == 2.0
        # A huge declaration is capped at the ceiling.
        fetcher.note_crawl_delay("b.test", 10_000.0)
        assert fetcher._host_delay["b.test"] == CRAWL_DELAY_CEILING
        # Below the configured floor, the floor holds.
        fetcher.note_crawl_delay("c.test", 0.05)
        assert fetcher._host_delay["c.test"] == 0.3
        # None, zero, and negative leave no override, so the floor applies later.
        for host, declared in [("d.test", None), ("e.test", 0), ("f.test", -5)]:
            fetcher.note_crawl_delay(host, declared)
            assert host not in fetcher._host_delay
    finally:
        await fetcher.aclose()


async def test_crawl_delay_spaces_calls_beyond_the_configured_floor():
    # A robots Crawl-delay noted for a host raises the wait above the small
    # configured floor, so two calls to that host are spaced by the declared
    # delay, not the floor.
    declared = 0.3
    async with LoopbackServer(routes={"/a": Route(), "/b": Route()}) as server:
        fetcher = loopback_fetcher(server, CrawlLimits(politeness_delay=0.01))
        fetcher.note_crawl_delay("site.test", declared)
        await fetcher.fetch(f"http://site.test:{server.port}/a")
        await fetcher.fetch(f"http://site.test:{server.port}/b")
        await fetcher.aclose()
    assert len(server.exchanges) == 2
    assert server.exchanges[1].at - server.exchanges[0].at >= declared


# --- IPv6 wire path: real socket, bracketed Host header ---

def _can_bind_ipv6_loopback() -> bool:
    # Runs at collection time, so it must never raise. WSL2 and some CI images
    # cannot assign ::1 (errno 99), and a locked sandbox can deny the AF_INET6
    # socket outright. Both cases skip the test rather than abort collection, so
    # the create and bind pair sits fully inside the guard.
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
            sock.bind(("::1", 0))
        return True
    except OSError:
        return False


@pytest.mark.skipif(not _can_bind_ipv6_loopback(), reason="cannot bind ::1 on this host")
async def test_ipv6_wire_path_brackets_host_header():
    async with LoopbackServer(bind_host="::1") as server:
        fetcher = loopback_fetcher(server, resolver=identity_resolver)
        outcome = await fetcher.fetch(f"http://[::1]:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert server.exchanges[0].headers["host"] == f"[::1]:{server.port}"


# --- probe: identity check that reads no body but still walks redirects ---

async def test_probe_root_returns_final_url_and_status():
    async with LoopbackServer() as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.probe(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, ProbeResult)
    assert outcome.status == 200
    assert outcome.final_url == f"http://site.test:{server.port}/"
    assert len(server.exchanges) == 1


async def test_probe_lands_final_url_on_the_last_redirect_hop():
    async with LoopbackServer(
        routes={"/a": Route(status=302, headers={"location": "/b"}), "/b": Route()}
    ) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.probe(f"http://site.test:{server.port}/a")
        await fetcher.aclose()
    assert isinstance(outcome, ProbeResult)
    assert outcome.status == 200
    assert outcome.final_url == f"http://site.test:{server.port}/b"
    assert [e.target for e in server.exchanges] == ["/a", "/b"]


async def test_probe_returns_terminal_4xx_status():
    # A 404 is the origin's answer, not a probe failure. The API layer decides
    # what a terminal status means, so the probe just reports it.
    async with LoopbackServer(routes={"/": Route(status=404)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.probe(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, ProbeResult)
    assert outcome.status == 404
    assert len(server.exchanges) == 1


async def test_probe_walks_full_redirect_chain_under_small_attempt_cap():
    # A page_cap=1 fetcher derives attempt_cap=3, but a probe must still follow a
    # legitimate landing chain up to redirect_hops. The probe grants its own walk
    # enough attempts, so a four redirect chain (five rounds) lands instead of
    # tripping the cap derived from the page budget partway through.
    async with LoopbackServer(routes=_redirect_routes(4)) as server:
        fetcher = loopback_fetcher(server, CrawlLimits(page_cap=1, politeness_delay=0))
        outcome = await fetcher.probe(f"http://site.test:{server.port}/r0")
        await fetcher.aclose()
    assert isinstance(outcome, ProbeResult)
    assert outcome.status == 200
    assert outcome.final_url == f"http://site.test:{server.port}/r4"
    assert [e.target for e in server.exchanges] == [f"/r{i}" for i in range(5)]


async def test_probe_never_reads_the_body():
    # The server dribbles its body a chunk at a time. The probe returns at the
    # response headers and closes the connection, so only the first chunk or two
    # ever leaves before the writes fail. Pinning bytes_sent far under the body
    # proves probe cost does not scale with body size.
    big = b"x" * (1024 * 1024)
    async with LoopbackServer(routes={"/": Route(body=big, chunk_delay=0.02)}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.probe(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, ProbeResult)
    assert outcome.status == 200
    assert server.bytes_sent < 100_000
