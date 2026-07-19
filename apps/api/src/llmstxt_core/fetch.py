"""SSRF-hardened fetcher: resolve, validate, connect by IP.

The invariant is that every address the connect walk touches is a validated
one. Every request resolves the hostname itself, validates every returned
record, and connects only to those validated addresses, walking them in
resolver order until one answers, all while carrying the original name in the
Host header and TLS SNI. No second resolution exists, so a DNS answer that
changes between check and use has nothing to win.

URLs exist in two forms here and must never mix. The logical URL carries
the hostname and is all callers ever see (redirect targets resolve against
it, results and errors name it). The wire URL carries the IP literal and
never leaves this module.
"""
import asyncio
import io
import ipaddress
import re
import socket
import ssl
import time
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

import brotli
import httpx
import zstandard

USER_AGENT = "llmstxt-host/0.1 (+https://llmstxt.host)"
DEFAULT_ALLOWED_PORTS = frozenset({80, 443})

# A robots.txt can ask crawlers to wait this many seconds between hits. We honor
# it, but cap it here: a hostile or absurd Crawl-delay would otherwise stall a
# job for the whole crawl deadline while fetching almost nothing.
CRAWL_DELAY_CEILING = 10.0

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_DEFAULT_PORTS = {"http": 80, "https": 443}

# The two bytes every gzip member opens with (RFC 1952). Leftover bytes that
# begin with them mark another member to inflate.
_GZIP_MAGIC = b"\x1f\x8b"

# gzip members can be glued end to end. Each member boundary hands the whole
# remaining tail back through unused_data, so walking them is quadratic in the
# count. Cap how many we honor: a real concatenated body carries a handful, and
# a body claiming thousands is junk we stop reading rather than pay for.
_MAX_MEMBERS = 64

# NAT64 maps its low 32 bits onto IPv4, so 64:ff9b::7f00:1 reaches 127.0.0.1
# on a dual-stack host while is_global still reports True. That is the one
# range here the flag genuinely gets wrong, so CIDR membership must deny it.
# ::/96 is the old IPv4-compatible block: ::7f00:1 embeds 127.0.0.1 and
# reports is_global True the same way, so it must be denied too. It does not
# overlap the IPv4-mapped ::ffff:0:0/96 range (those set bits 80-95), so a
# legitimate mapped public address such as ::ffff:8.8.8.8 stays allowed.
# 100.100.100.200 (Tailscale MagicDNS, also a cloud metadata alias) and
# 169.254.169.254 are both already non-global. They stay listed as defense in
# depth to keep the metadata intent explicit, not because is_global would let
# them through.
_DENIED_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("::/96"),
    ipaddress.ip_network("100.100.100.200/32"),
    ipaddress.ip_network("169.254.169.254/32"),
)

FetchKind = Literal[
    "blocked", "disallowed", "transport", "body_cap", "encoding", "redirect", "attempt_cap", "deadline", "nxdomain"
]

# getaddrinfo signals a name that does not exist with EAI_NONAME and a name
# that exists but has no address record with EAI_NODATA. Both are permanent, so
# they become nxdomain rather than a retryable transport fault. EAI_NODATA is
# missing on some platforms, so guard the lookup.
_NXDOMAIN_ERRNOS = frozenset(
    e for e in (getattr(socket, "EAI_NONAME", None), getattr(socket, "EAI_NODATA", None)) if e is not None
)

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
AddressPolicy = Callable[[IPAddress], bool]
AllowUrl = Callable[[str], Awaitable[bool]]
Resolver = Callable[[str, int], Awaitable[list[str]]]


def address_allowed(ip: IPAddress) -> bool:
    """Default-deny: connectable only when is_global says so, the address is
    not multicast, and no denied range claims it."""
    if isinstance(ip, ipaddress.IPv6Address):
        mapped = ip.ipv4_mapped
        if mapped is not None:
            ip = mapped
    if not ip.is_global:
        return False
    if ip.is_multicast:
        # IPv4 224/4 and IPv6 ff00::/8 report is_global True on 3.13, so the
        # is_global gate alone would admit a multicast literal.
        return False
    return not any(ip in network for network in _DENIED_NETWORKS)


@dataclass
class CrawlLimits:
    """Everything that bounds a crawl. Passed explicitly, never read from
    the environment."""

    page_cap: int = 100
    attempt_cap: int | None = None
    crawl_deadline: float = 300.0
    politeness_delay: float = 0.3
    body_cap: int = 5 * 1024 * 1024
    connect_timeout: float = 10.0
    read_timeout: float = 15.0
    write_timeout: float = 10.0
    pool_timeout: float = 5.0
    redirect_hops: int = 5
    truncate_chars: int = 5000

    def __post_init__(self) -> None:
        if self.attempt_cap is None:
            # Default the attempt budget to three times the page cap, so a
            # small --max-pages does not silently allow hundreds of fetches.
            self.attempt_cap = 3 * self.page_cap


@dataclass
class FetchedResponse:
    url: str
    status: int
    content_type: str
    etag: str | None
    last_modified: str | None
    content: bytes
    text: str
    redirect_chain: list[str] = field(default_factory=list)
    truncated: bool = False


@dataclass
class FetchFailure:
    url: str
    kind: FetchKind
    detail: str
    redirect_chain: list[str] = field(default_factory=list)


@dataclass
class ProbeResult:
    """What a probe learns without reading a body: where the redirect walk
    landed and the status it answered with. No redirect chain here, FetchFailure
    carries that for the failure cases."""

    final_url: str
    status: int


FetchOutcome = FetchedResponse | FetchFailure


@dataclass
class _Terminal:
    """The last hop of a redirect walk, before either public method shapes it.
    body is None for a probe, which stops at the headers and never reads it."""

    url: str
    response: httpx.Response
    body: bytes | None
    truncated: bool
    chain: list[str]


def _inflate_member(wbits: int, data: bytes | bytearray, out: bytearray, cap: int) -> tuple[bytes, bool]:
    """Inflate one member into out, stopping once out would pass cap. Returns
    the bytes left after this member and whether the member reached its end.
    Raises zlib.error only when the compressed data itself is broken."""
    obj = zlib.decompressobj(wbits)
    remaining: bytes | bytearray = data
    while True:
        budget = cap + 1 - len(out)
        if budget <= 0:
            break
        out.extend(obj.decompress(remaining, budget))
        remaining = obj.unconsumed_tail
        if not remaining:
            break
    return obj.unused_data, obj.eof


def bounded_inflate(raw: bytes | bytearray, cap: int) -> bytes | None:
    """Inflate a gzip, zlib, or raw deflate body without ever letting the output
    grow past cap. Returns None when the decoded size would exceed cap. Raises
    zlib.error when the first member is broken or arrives truncated.

    wbits=47 auto-detects a gzip or zlib header. Raw deflate carries no header,
    so a body the header pass cannot decompress at all is retried once as raw
    deflate. A body that decompresses but ends early is a truncated first
    member, not a headerless one, so it never falls back and never returns as
    a success.
    """
    out = bytearray()
    try:
        leftover, eof = _inflate_member(47, raw, out, cap)
    except zlib.error:
        out.clear()
        leftover, eof = _inflate_member(-15, raw, out, cap)
    # The cap check runs first, so a body decoded past the cap returns None
    # before anything looks at the truncation flag.
    if len(out) > cap:
        return None
    if not eof:
        # The first member decoded cleanly but stopped before its final block,
        # so the body arrived truncated. Mark it a broken stream, which the
        # caller maps to a transient transport failure.
        raise zlib.error("stream ended before its final block")
    # Only a gzip stream glues members end to end (RFC 1952). A zlib or raw
    # deflate stream ends at its first member, so any trailing bytes are junk we
    # ignore, the way browsers and curl do.
    if raw[:2] != _GZIP_MAGIC:
        return bytes(out)
    # Walk any further gzip members, bounded by _MAX_MEMBERS. After the first
    # complete member the walk is lenient: a corrupt or truncated continuation
    # cannot be told apart from junk that happens to start with the magic, and
    # every completed member is whole data, so keep those and drop the rest.
    members = 1
    while leftover.startswith(_GZIP_MAGIC) and members < _MAX_MEMBERS:
        members += 1
        try:
            leftover, eof = _inflate_member(31, leftover, out, cap)
        except zlib.error:
            break
        if len(out) > cap:
            return None
        if not eof:
            break
    return bytes(out)


def bounded_brotli(raw: bytes | bytearray, cap: int) -> bytes | None:
    """Decode a brotli body without ever letting the output grow past cap.
    Returns None when the decoded size would exceed cap. Raises when the stream
    ends before its final block, the way a truncated body arrives.

    Each pull asks the decoder for at most the bytes left under the cap and
    leaves the rest buffered, so a bomb inflates only far enough to trip the cap
    check and never all at once. Mirrors bounded_inflate's contract for gzip.
    """
    d = brotli.Decompressor()
    out = bytearray()
    data: bytes | bytearray = raw
    while True:
        budget = cap + 1 - len(out)
        chunk = d.process(data, budget)
        # The whole input goes in on the first call and is buffered inside the
        # decoder, so later pulls feed it nothing and just drain that buffer.
        data = b""
        out += chunk
        if len(out) > cap:
            return None
        if d.is_finished():
            return bytes(out)
        if not chunk and d.can_accept_more_data():
            raise ValueError("brotli stream ended before its final block")


def bounded_zstd(raw: bytes | bytearray, cap: int) -> bytes | None:
    """Decode a zstd body without ever letting the output grow past cap. Returns
    None when the decoded size would exceed cap. Raises zstandard.ZstdError when
    the stream ends before its final block, the way a truncated body arrives.

    Reading cap + 1 bytes off the stream decoder stops a bomb at the boundary
    instead of inflating the whole frame. Default stream_reader stops at the first
    frame boundary, which is what an HTTP content-encoding zstd body is, so bytes
    trailing a complete frame are tolerated the way gzip tolerates trailing junk.
    """
    raw = bytes(raw)
    out = zstandard.ZstdDecompressor().stream_reader(io.BytesIO(raw)).read(cap + 1)
    if len(out) > cap:
        return None
    # A truncated frame reads back as a clean short read with no error, unlike
    # gzip and brotli which raise. Decode once more to confirm the frame closed
    # before this counts as a success. The read above already proved the body
    # fits under the cap, so this second pass stays bounded too.
    check = zstandard.ZstdDecompressor().decompressobj()
    check.decompress(raw)
    if not check.eof:
        raise zstandard.ZstdError("zstd stream ended before its final block")
    return out


# Each content-encoding we decode maps to its bounded decoder and the errors
# that decoder raises on a corrupt or truncated body. Every decoder shares one
# contract: return the decoded bytes, None when the output would exceed the
# cap, or raise one of these on broken input.
_DecoderEntry = tuple[Callable[[bytes | bytearray, int], bytes | None], tuple[type[Exception], ...]]
_DECODERS: dict[str, _DecoderEntry] = {
    "gzip": (bounded_inflate, (zlib.error,)),
    "x-gzip": (bounded_inflate, (zlib.error,)),
    "deflate": (bounded_inflate, (zlib.error,)),
    "br": (bounded_brotli, (brotli.error, ValueError)),
    "zstd": (bounded_zstd, (zstandard.ZstdError,)),
}

# What we will accept on the wire, read off the decoder table so the two cannot
# drift: adding a decoder without updating this set would refuse the encoding
# before the decoder ever ran. We still ask for identity and never advertise the
# compressed forms, but a server that sends one anyway gets decoded rather than
# refused, so a healthy page is not reported unreachable. Advertising them
# instead would let a cooperating server compress a large page past the cap and
# have it dropped, where identity would have truncated it and kept the first
# bytes. Anything else, a comma list of encodings included, is still refused by
# name rather than handed to an external decoder.
_SUPPORTED_ENCODINGS = frozenset({"", "identity"}) | _DECODERS.keys()


def _decode_body(url: str, encoding: str, raw: bytes | bytearray, cap: int) -> bytes | FetchFailure:
    """Turn wire bytes into content bytes, honoring content-encoding ourselves.

    Reading raw bytes and decoding here on purpose bypasses httpx's automatic
    decoders. Every decoder above is bounded, so peak output stays under the cap
    no matter how a body inflates, which httpx's own decoders would not promise.
    """
    if encoding in ("", "identity"):
        return bytes(raw)
    entry = _DECODERS.get(encoding)
    if entry is not None:
        decoder, errors = entry
        try:
            decoded = decoder(raw, cap)
        except errors as exc:
            return FetchFailure(url=url, kind="transport", detail=f"corrupt {encoding} body: {exc}")
        if decoded is None:
            return FetchFailure(url=url, kind="body_cap", detail=f"decoded body over {cap} bytes")
        return decoded
    # We requested identity and will not hand untrusted bytes to an unknown
    # decoder, so an encoding we do not recognize is refused. A comma list like
    # "gzip, gzip" is not one supported token either, so it lands here on purpose
    # rather than being unwrapped layer by layer. This is a policy refusal, not a
    # size event, and never retried.
    return FetchFailure(url=url, kind="encoding", detail=f"unsupported content-encoding {encoding!r}")


# A charset named inside an early HTML <meta> tag. Matches the value in both the
# <meta charset="x"> short form and the http-equiv form that carries the charset
# inside its content-type string, quoted or bare.
_META_CHARSET = re.compile(rb'charset\s*=\s*["\']?\s*([a-zA-Z0-9_.:\-]+)', re.IGNORECASE)


def _decode_text(body: bytes, http_charset: str | None, content_type: str) -> str:
    """Decode a body to text, picking the charset the way a browser does.

    Precedence follows the WHATWG order: a byte-order mark first, then the HTTP
    charset, then an early <meta charset> for HTML, then a UTF-8 fallback. Every
    step replaces malformed bytes rather than failing, so a mislabeled page still
    yields text. Consulting the meta tag matters because a header with no charset
    otherwise decodes a windows-1252 page as UTF-8 and mangles it.
    """
    # A byte-order mark names the encoding outright and outranks every header.
    # Check UTF-32 before UTF-16, since the UTF-16 LE mark is a prefix of the
    # UTF-32 LE one. The UTF-16 and UTF-32 codecs strip their own mark, and
    # utf-8-sig drops the UTF-8 one.
    if body.startswith(b"\x00\x00\xfe\xff") or body.startswith(b"\xff\xfe\x00\x00"):
        return body.decode("utf-32", errors="replace")
    if body.startswith(b"\xef\xbb\xbf"):
        return body.decode("utf-8-sig", errors="replace")
    if body.startswith(b"\xff\xfe") or body.startswith(b"\xfe\xff"):
        return body.decode("utf-16", errors="replace")
    if http_charset:
        try:
            return body.decode(http_charset, errors="replace")
        except (LookupError, ValueError):
            # A name that is not a codec at all (charset=not-a-codec) raises
            # LookupError, and a name that looks up but still cannot decode
            # (charset=undefined) raises UnicodeError, a ValueError. Both fall
            # through to the meta tag and the UTF-8 fallback rather than failing
            # the fetch.
            pass
    if "html" in content_type.lower():
        # Scan only the first 1024 bytes, the WHATWG prescan bound, so this stays
        # cheap and never walks a whole large page.
        match = _META_CHARSET.search(body[:1024])
        if match is not None:
            try:
                return body.decode(match.group(1).decode("ascii", errors="replace"), errors="replace")
            except (LookupError, ValueError):
                # Same as the HTTP charset above: an unknown name raises
                # LookupError, and a name like "undefined" that looks up but
                # cannot decode raises UnicodeError. Fall through to UTF-8.
                pass
    return body.decode("utf-8", errors="replace")


async def _system_resolve(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    # sockaddr[0] is typed str | int in typeshed, so coerce to str for mypy.
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def _host_header(host: str, port: int, scheme: str) -> str:
    # Bracket an IPv6 literal so the Host header stays valid. A bare colon in
    # the address would otherwise read as a host and port split. The port rides
    # along only when it is not the scheme default.
    literal = f"[{host}]" if ":" in host else host
    if port == _DEFAULT_PORTS[scheme]:
        return literal
    return f"{literal}:{port}"


def _caused_by_tls(exc: BaseException) -> bool:
    # Walk the cause and context chain: httpx wraps a TLS handshake failure in
    # a ConnectError, so the ssl.SSLError sits a link or two below the top.
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, ssl.SSLError):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _error_detail(exc: BaseException) -> str:
    # Some httpx errors (ConnectTimeout) stringify to an empty string, so name
    # the type rather than report a blank detail.
    return str(exc) or type(exc).__name__


class Fetcher:
    """One instance per crawl, owns the deadline, the attempt count, and
    per-host politeness. The keyword seams exist for tests (loopback
    servers bind ephemeral ports and mint their own certificates), not for
    production configuration."""

    def __init__(
        self,
        limits: CrawlLimits,
        *,
        resolver: Resolver | None = None,
        address_policy: AddressPolicy = address_allowed,
        allowed_ports: frozenset[int] = DEFAULT_ALLOWED_PORTS,
        verify: bool | ssl.SSLContext = True,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.limits = limits
        self.attempts = 0
        self._resolver = resolver or _system_resolve
        self._address_policy = address_policy
        self._allowed_ports = allowed_ports
        self._deadline = time.monotonic() + limits.crawl_deadline
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._last_request: dict[str, float] = {}
        # The politeness delay for each host once a robots Crawl-delay raises it
        # above the configured floor. A host with no entry falls back to it.
        self._host_delay: dict[str, float] = {}
        self._client = httpx.AsyncClient(
            transport=transport,
            verify=verify,
            trust_env=False,
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
            limits=httpx.Limits(max_keepalive_connections=0),
            timeout=httpx.Timeout(
                connect=limits.connect_timeout,
                read=limits.read_timeout,
                write=limits.write_timeout,
                pool=limits.pool_timeout,
            ),
        )

    def remaining_time(self) -> float:
        return self._deadline - time.monotonic()

    def note_crawl_delay(self, host: str, declared: float | None) -> None:
        """Record a robots Crawl-delay for a host. The declared value is capped
        at CRAWL_DELAY_CEILING, and the effective wait between hits is the
        larger of that and the configured floor. A missing, zero, or negative
        declaration leaves the floor in place."""
        if declared is None or declared <= 0:
            return
        self._host_delay[host] = max(self.limits.politeness_delay, min(declared, CRAWL_DELAY_CEILING))

    async def aclose(self) -> None:
        await self._client.aclose()

    async def fetch(
        self,
        url: str,
        *,
        allow_url: AllowUrl | None = None,
        max_hops: int | None = None,
        politeness: bool = True,
        body_cap: int | None = None,
    ) -> FetchOutcome:
        result = await self._walk(
            url,
            allow_url=allow_url,
            max_hops=max_hops,
            politeness=politeness,
            body_cap=body_cap,
            headers_only=False,
            attempt_cap=None,
        )
        if isinstance(result, FetchFailure):
            return result
        response = result.response
        body = result.body
        assert body is not None  # a full fetch always reads a body
        content_type = response.headers.get("content-type", "")
        text = _decode_text(body, response.charset_encoding, content_type)
        return FetchedResponse(
            url=result.url,
            status=response.status_code,
            content_type=content_type,
            etag=response.headers.get("etag"),
            last_modified=response.headers.get("last-modified"),
            content=body,
            text=text,
            redirect_chain=result.chain,
            truncated=result.truncated,
        )

    async def probe(self, url: str) -> ProbeResult | FetchFailure:
        """Walk the redirects like fetch, with the same validation at each hop,
        but stop at the final hop's status and headers without reading the body.
        Used to confirm an origin serves something and to learn its landing
        host before committing to crawl it. The walk gets its own attempt
        allowance so a full redirect chain lands even when a small page cap
        derives a tighter attempt budget."""
        attempt_cap = self.limits.attempt_cap
        assert attempt_cap is not None  # __post_init__ resolves it from page_cap
        # The walk spends one attempt for each redirect hop, one for the terminal
        # hop, and one more if the terminal answers 5xx and retries. Grant at
        # least that many so a legitimate landing chain never trips the cap the
        # crawl's page budget derived for fetches that read whole pages.
        result = await self._walk(
            url,
            allow_url=None,
            max_hops=None,
            politeness=True,
            body_cap=None,
            headers_only=True,
            attempt_cap=max(attempt_cap, self.limits.redirect_hops + 2),
        )
        if isinstance(result, FetchFailure):
            return result
        return ProbeResult(final_url=result.url, status=result.response.status_code)

    async def _walk(
        self,
        url: str,
        *,
        allow_url: AllowUrl | None,
        max_hops: int | None,
        politeness: bool,
        body_cap: int | None,
        headers_only: bool,
        attempt_cap: int | None,
    ) -> _Terminal | FetchFailure:
        hops = self.limits.redirect_hops if max_hops is None else max_hops
        cap = self.limits.attempt_cap if attempt_cap is None else attempt_cap
        assert cap is not None  # __post_init__ resolves it from page_cap
        chain: list[str] = []
        try:
            logical = httpx.URL(url)
        except httpx.InvalidURL as exc:
            return FetchFailure(url=url, kind="blocked", detail=f"unparseable URL: {exc}")
        for _ in range(hops + 1):
            problem = self._target_problem(logical)
            if problem is not None:
                return FetchFailure(url=str(logical), kind="blocked", detail=problem, redirect_chain=chain)
            if allow_url is not None and not await allow_url(str(logical)):
                return FetchFailure(
                    url=str(logical), kind="disallowed", detail="vetoed by allow_url", redirect_chain=chain
                )
            outcome = await self._polite_round(logical, politeness, body_cap, headers_only, cap)
            if isinstance(outcome, FetchFailure):
                outcome.redirect_chain = chain
                return outcome
            response, body, truncated = outcome
            if response.status_code in _REDIRECT_STATUSES:
                location = response.headers.get("location", "").strip()
                if not location:
                    return FetchFailure(
                        url=str(logical), kind="redirect", detail="redirect without a Location", redirect_chain=chain
                    )
                try:
                    # Resolved against the LOGICAL url on purpose: the wire
                    # url carries the IP literal, and joining against it
                    # would lose the hostname for every later hop.
                    target = logical.join(location).copy_with(fragment=None)
                except httpx.InvalidURL as exc:
                    return FetchFailure(
                        url=str(logical), kind="redirect", detail=f"unresolvable Location: {exc}", redirect_chain=chain
                    )
                chain.append(str(logical))
                logical = target
                continue
            return _Terminal(url=str(logical), response=response, body=body, truncated=truncated, chain=chain)
        return FetchFailure(
            url=str(logical), kind="redirect", detail=f"more than {hops} redirects", redirect_chain=chain
        )

    def _target_problem(self, logical: httpx.URL) -> str | None:
        if logical.scheme not in _DEFAULT_PORTS:
            return f"scheme {logical.scheme!r} not allowed"
        if not logical.host:
            return "URL has no host"
        if logical.username or logical.password:
            # A crawler never needs credentials in the URL. Refusing them here
            # keeps an authority like http://real.site@evil.test/ from slipping
            # past a later scope check that reads the host.
            return "userinfo not allowed in URL"
        # port 0 is a real port on the wire, not "unset", so keep it distinct
        # from a missing port. Only a truly absent port falls back to the default.
        port = logical.port if logical.port is not None else _DEFAULT_PORTS[logical.scheme]
        if port not in self._allowed_ports:
            return f"port {port} not allowed"
        return None

    async def _polite_round(
        self, logical: httpx.URL, politeness: bool, body_cap: int | None, headers_only: bool, attempt_cap: int
    ) -> tuple[httpx.Response, bytes | None, bool] | FetchFailure:
        # raw_host is the ASCII/punycode authority. The decoded .host would be
        # Unicode for an IDN, and that cannot go in a Host header or SNI. This
        # single value feeds DNS, politeness, the Host header, and SNI.
        host = logical.raw_host.decode("ascii").lower()
        if not politeness:
            return await self._round_with_retry(
                logical, host, body_cap, wait=False, headers_only=headers_only, attempt_cap=attempt_cap
            )
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            return await self._round_with_retry(
                logical, host, body_cap, wait=True, headers_only=headers_only, attempt_cap=attempt_cap
            )

    async def _round_with_retry(
        self, logical: httpx.URL, host: str, body_cap: int | None, *, wait: bool, headers_only: bool, attempt_cap: int
    ) -> tuple[httpx.Response, bytes | None, bool] | FetchFailure:
        outcome = await self._one_round(logical, host, body_cap, wait=wait, headers_only=headers_only, attempt_cap=attempt_cap)
        retryable = (
            outcome.kind == "transport"
            if isinstance(outcome, FetchFailure)
            else outcome[0].status_code >= 500
        )
        # With no budget left the retry would only ever return attempt_cap, so
        # it would trade a real 5xx response for a meaningless cap failure.
        if not retryable or self.attempts >= attempt_cap:
            return outcome
        # One retry: the politeness delay is re-waited and resolution plus
        # validation re-run from scratch. A second failure is final.
        return await self._one_round(logical, host, body_cap, wait=wait, headers_only=headers_only, attempt_cap=attempt_cap)

    async def _one_round(
        self, logical: httpx.URL, host: str, body_cap: int | None, *, wait: bool, headers_only: bool, attempt_cap: int
    ) -> tuple[httpx.Response, bytes | None, bool] | FetchFailure:
        if self.attempts >= attempt_cap:
            return FetchFailure(url=str(logical), kind="attempt_cap", detail="fetch attempt cap reached")
        if self.remaining_time() <= 0:
            return FetchFailure(url=str(logical), kind="deadline", detail="crawl deadline expired")
        if wait:
            delay = self._host_delay.get(host, self.limits.politeness_delay)
            pause = self._last_request.get(host, float("-inf")) + delay - time.monotonic()
            if pause > 0:
                # A pause that runs to or past the deadline would sleep the whole
                # delay only to fail the recheck after. Fail now instead: nothing
                # is burned, and the timeout handed to the resolver below stays
                # positive.
                if pause >= self.remaining_time():
                    return FetchFailure(url=str(logical), kind="deadline", detail="crawl deadline expired")
                await asyncio.sleep(pause)
        port = logical.port if logical.port is not None else _DEFAULT_PORTS[logical.scheme]
        try:
            addresses = await asyncio.wait_for(self._resolver(host, port), timeout=self.remaining_time())
        except TimeoutError as exc:
            # The wait_for bound is the crawl deadline, so a resolver timeout
            # here means the deadline expired, not a name-server fault.
            return FetchFailure(url=str(logical), kind="deadline", detail=f"crawl deadline expired during DNS: {exc}")
        except OSError as exc:
            # getaddrinfo raises gaierror for both permanent and transient
            # failures. Only a name that does not exist or has no address record
            # is permanent and becomes nxdomain. EAI_AGAIN and every other errno
            # stay transport, so the retry and the RFC 9309 disallow of an
            # unreachable robots are unchanged.
            if isinstance(exc, socket.gaierror) and exc.errno in _NXDOMAIN_ERRNOS:
                return FetchFailure(url=str(logical), kind="nxdomain", detail=f"name does not resolve: {exc}")
            return FetchFailure(url=str(logical), kind="transport", detail=f"DNS failure: {exc}")
        if not addresses:
            # An empty answer is the same fact as EAI_NODATA: the name resolved
            # to no usable address, which is permanent, not a transport hiccup.
            # A custom resolver must raise on a transient backend failure, never
            # return an empty list, or that failure would be misclassified as
            # permanent. The system resolver honors this.
            return FetchFailure(url=str(logical), kind="nxdomain", detail="DNS returned no records")
        # The built-in resolver dedups, but a custom Resolver need not. Drop
        # duplicates in order so the walk never spends a connect timeout on the
        # same dead record twice.
        addresses = list(dict.fromkeys(addresses))
        try:
            records = [ipaddress.ip_address(a) for a in addresses]
        except ValueError as exc:
            return FetchFailure(url=str(logical), kind="transport", detail=f"unparseable DNS record: {exc}")
        if not all(self._address_policy(record) for record in records):
            # A mixed record set is refused outright. Skipping just the bad
            # records would hand the attacker a knob for which one we use.
            return FetchFailure(url=str(logical), kind="blocked", detail="resolved to a blocked address")
        host_header = _host_header(host, port, logical.scheme)
        extensions: dict[str, Any] = {"sni_hostname": host} if logical.scheme == "https" else {}
        # One shared client means one cookie jar. Clearing it before each round
        # stops a Set-Cookie from one logical host reaching another that only
        # shares its wire IP.
        self._client.cookies.clear()
        # One round is one attempt no matter how many records the walk below
        # tries, so count it once, up front.
        self.attempts += 1
        response: httpx.Response | None = None
        try:
            # The whole wire round (send plus body streaming) is bounded by the
            # crawl deadline recomputed here, after the politeness wait. httpx
            # read timeouts only fire on per-read inactivity, so a server
            # trickling one byte per interval slips past them. The deadline does not.
            async with asyncio.timeout(max(self.remaining_time(), 0.0)):
                # Walk the validated addresses in resolver order and connect to
                # the first that answers. A stale AAAA record listed ahead of a
                # live A record is common in the wild. A connect failure means no
                # request reached the server, and every address was verified
                # against the same logical hostname, so moving to the next one is
                # safe. The whole walk stays inside the crawl deadline above.
                for index, address in enumerate(addresses):
                    # copy_with brackets IPv6 literals correctly.
                    wire = logical.copy_with(host=address)
                    request = self._client.build_request(
                        "GET", wire, headers={"Host": host_header}, extensions=extensions
                    )
                    try:
                        response = await self._client.send(request, stream=True)
                    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                        # A certificate belongs to the logical hostname, not to
                        # one address, so a TLS failure repeats on every record.
                        # Moving to the next address would only mask it, so
                        # surface the real cause instead of walking on.
                        if _caused_by_tls(exc) or index == len(addresses) - 1:
                            raise
                        continue
                    break
                assert response is not None  # the walk either connects or re-raises
                if response.status_code in _REDIRECT_STATUSES:
                    return response, None, False
                if headers_only:
                    # A probe wants the status and headers, nothing more. Return
                    # before the encoding and body cap invariants, and let the
                    # finally close the response without a byte read.
                    return response, None, False
                encoding = response.headers.get("content-encoding", "").strip().lower()
                if encoding not in _SUPPORTED_ENCODINGS:
                    # Refuse an encoding we will not decode before the body
                    # streams, so a brotli or zstd response costs no bandwidth.
                    # _decode_body carries the same refusal as a backstop.
                    return FetchFailure(
                        url=str(logical), kind="encoding", detail=f"unsupported content-encoding {encoding!r}"
                    )
                cap = body_cap if body_cap is not None else self.limits.body_cap
                truncated = False
                raw = bytearray()
                # aiter_raw yields the undecoded wire bytes, so this cap bounds
                # real memory. A compression bomb cannot inflate before the
                # check the way httpx's own decoder would. Peak per fetch is the
                # raw buffer plus the decoded output, each capped at body_cap.
                async for chunk in response.aiter_raw():
                    raw.extend(chunk)
                    if len(raw) > cap:
                        # A real large page arrives uncompressed under our
                        # identity request. The docs specs that blow the cap
                        # (ECMAScript, WHATWG HTML) carry everything llms.txt
                        # needs at the top, so keep the first cap bytes and
                        # stop reading. A body that claims compression here is
                        # the bomb or misbehaving case and is dropped instead.
                        if encoding not in ("", "identity"):
                            return FetchFailure(
                                url=str(logical), kind="body_cap", detail=f"body over {cap} bytes"
                            )
                        del raw[cap:]
                        truncated = True
                        break
                body = _decode_body(str(logical), encoding, raw, cap)
                if isinstance(body, FetchFailure):
                    return body
                return response, body, truncated
        except TimeoutError:
            return FetchFailure(url=str(logical), kind="deadline", detail="crawl deadline expired mid-response")
        except httpx.RemoteProtocolError as exc:
            message = _error_detail(exc)
            if "location" in message.lower():
                # httpx pre-parses the Location header even with redirects off,
                # and a malformed one raises here on send. That is a bad
                # redirect target, not a transport fault, so it is not retried.
                return FetchFailure(url=str(logical), kind="redirect", detail=f"unresolvable Location: {message}")
            return FetchFailure(url=str(logical), kind="transport", detail=message)
        except httpx.HTTPError as exc:
            return FetchFailure(url=str(logical), kind="transport", detail=_error_detail(exc))
        finally:
            if response is not None:
                await response.aclose()
            self._last_request[host] = time.monotonic()
