import asyncio
import gzip
import ipaddress
import os
import socket
import ssl
import time
import zlib

import httpx
import pytest
import trustme

from llmstxt_core.fetch import (
    DEFAULT_ALLOWED_PORTS,
    CrawlLimits,
    FetchedResponse,
    Fetcher,
    FetchFailure,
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


async def test_redirect_hop_resolving_private_refused_at_that_hop():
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
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/a")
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


async def test_deadline_refuses_new_requests():
    async with LoopbackServer() as server:
        fetcher = loopback_fetcher(server, CrawlLimits(politeness_delay=0, crawl_deadline=0))
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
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


async def test_brotli_content_encoding_is_refused():
    # We never installed a brotli decoder and will not hand untrusted bytes to
    # one. An unsupported encoding is refused by name, not silently decoded.
    headers = {"content-encoding": "br", "content-type": "text/html"}
    async with LoopbackServer(routes={"/": Route(headers=headers, body=b"whatever")}) as server:
        fetcher = loopback_fetcher(server)
        outcome = await fetcher.fetch(f"http://site.test:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchFailure) and outcome.kind == "body_cap"
    assert "br" in outcome.detail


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


# --- IPv6 wire path: real socket, bracketed Host header ---

def _can_bind_ipv6_loopback() -> bool:
    sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    try:
        sock.bind(("::1", 0))
        return True
    except OSError:
        # WSL2 and some CI images cannot assign ::1 (errno 99). Skip there.
        return False
    finally:
        sock.close()


@pytest.mark.skipif(not _can_bind_ipv6_loopback(), reason="cannot bind ::1 on this host")
async def test_ipv6_wire_path_brackets_host_header():
    async with LoopbackServer(bind_host="::1") as server:
        fetcher = loopback_fetcher(server, resolver=identity_resolver)
        outcome = await fetcher.fetch(f"http://[::1]:{server.port}/")
        await fetcher.aclose()
    assert isinstance(outcome, FetchedResponse)
    assert server.exchanges[0].headers["host"] == f"[::1]:{server.port}"
