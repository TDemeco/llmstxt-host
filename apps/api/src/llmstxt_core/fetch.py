"""SSRF-hardened fetcher: resolve, validate, connect by IP.

The invariant is that the validated address is the connected address. Every
request resolves the hostname itself, validates every returned record, and
connects to one validated IP literal while carrying the original name in
the Host header and TLS SNI. No second resolution exists, so a DNS answer
that changes between check and use has nothing to win.

URLs exist in two forms here and must never mix. The logical URL carries
the hostname and is all callers ever see (redirect targets resolve against
it, results and errors name it). The wire URL carries the IP literal and
never leaves this module.
"""
import asyncio
import ipaddress
import socket
import ssl
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

USER_AGENT = "llmstxt-host/0.1 (+https://llmstxt.host)"
DEFAULT_ALLOWED_PORTS = frozenset({80, 443})

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_DEFAULT_PORTS = {"http": 80, "https": 443}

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
    body_cap: int = 2 * 1024 * 1024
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
    text: str
    redirect_chain: list[str] = field(default_factory=list)


@dataclass
class FetchFailure:
    url: str
    kind: str
    detail: str
    redirect_chain: list[str] = field(default_factory=list)


FetchOutcome = FetchedResponse | FetchFailure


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

    async def aclose(self) -> None:
        await self._client.aclose()

    async def fetch(
        self,
        url: str,
        *,
        allow_url: AllowUrl | None = None,
        max_hops: int | None = None,
        politeness: bool = True,
    ) -> FetchOutcome:
        hops = self.limits.redirect_hops if max_hops is None else max_hops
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
            outcome = await self._polite_round(logical, politeness)
            if isinstance(outcome, FetchFailure):
                outcome.redirect_chain = chain
                return outcome
            response, body = outcome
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
            assert body is not None  # non-redirect rounds always carry one
            try:
                text = body.decode(response.charset_encoding or "utf-8", errors="replace")
            except LookupError:
                # A bogus charset (charset=not-a-codec) makes decode raise
                # LookupError. Fall back to utf-8 rather than failing the fetch.
                text = body.decode("utf-8", errors="replace")
            return FetchedResponse(
                url=str(logical),
                status=response.status_code,
                content_type=response.headers.get("content-type", ""),
                etag=response.headers.get("etag"),
                last_modified=response.headers.get("last-modified"),
                text=text,
                redirect_chain=chain,
            )
        return FetchFailure(
            url=str(logical), kind="redirect", detail=f"more than {hops} redirects", redirect_chain=chain
        )

    def _target_problem(self, logical: httpx.URL) -> str | None:
        if logical.scheme not in _DEFAULT_PORTS:
            return f"scheme {logical.scheme!r} not allowed"
        if not logical.host:
            return "URL has no host"
        # port 0 is a real port on the wire, not "unset", so keep it distinct
        # from a missing port. Only a truly absent port falls back to the default.
        port = logical.port if logical.port is not None else _DEFAULT_PORTS[logical.scheme]
        if port not in self._allowed_ports:
            return f"port {port} not allowed"
        return None

    async def _polite_round(
        self, logical: httpx.URL, politeness: bool
    ) -> tuple[httpx.Response, bytes | None] | FetchFailure:
        # raw_host is the ASCII/punycode authority. The decoded .host would be
        # Unicode for an IDN, and that cannot go in a Host header or SNI. This
        # single value feeds DNS, politeness, the Host header, and SNI.
        host = logical.raw_host.decode("ascii").lower()
        if not politeness:
            return await self._round_with_retry(logical, host, wait=False)
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            return await self._round_with_retry(logical, host, wait=True)

    async def _round_with_retry(
        self, logical: httpx.URL, host: str, *, wait: bool
    ) -> tuple[httpx.Response, bytes | None] | FetchFailure:
        outcome = await self._one_round(logical, host, wait=wait)
        retryable = (
            outcome.kind == "transport"
            if isinstance(outcome, FetchFailure)
            else outcome[0].status_code >= 500
        )
        attempt_cap = self.limits.attempt_cap
        assert attempt_cap is not None  # __post_init__ resolves it from page_cap
        # With no budget left the retry would only ever return attempt_cap, so
        # it would trade a real 5xx response for a meaningless cap failure.
        if not retryable or self.attempts >= attempt_cap:
            return outcome
        # One retry: the politeness delay is re-waited and resolution plus
        # validation re-run from scratch. A second failure is final.
        return await self._one_round(logical, host, wait=wait)

    async def _one_round(
        self, logical: httpx.URL, host: str, *, wait: bool
    ) -> tuple[httpx.Response, bytes | None] | FetchFailure:
        attempt_cap = self.limits.attempt_cap
        assert attempt_cap is not None  # __post_init__ resolves it from page_cap
        if self.attempts >= attempt_cap:
            return FetchFailure(url=str(logical), kind="attempt_cap", detail="fetch attempt cap reached")
        if self.remaining_time() <= 0:
            return FetchFailure(url=str(logical), kind="deadline", detail="crawl deadline expired")
        if wait:
            pause = self._last_request.get(host, float("-inf")) + self.limits.politeness_delay - time.monotonic()
            if pause > 0:
                await asyncio.sleep(pause)
                # The wait can outlast the deadline. Recheck before spending any
                # of it on DNS, so the resolver bound below stays positive.
                if self.remaining_time() <= 0:
                    return FetchFailure(url=str(logical), kind="deadline", detail="crawl deadline expired")
        port = logical.port if logical.port is not None else _DEFAULT_PORTS[logical.scheme]
        try:
            addresses = await asyncio.wait_for(self._resolver(host, port), timeout=self.remaining_time())
        except TimeoutError as exc:
            # The wait_for bound is the crawl deadline, so a resolver timeout
            # here means the deadline expired, not a name-server fault.
            return FetchFailure(url=str(logical), kind="deadline", detail=f"crawl deadline expired during DNS: {exc}")
        except OSError as exc:
            return FetchFailure(url=str(logical), kind="transport", detail=f"DNS failure: {exc}")
        if not addresses:
            return FetchFailure(url=str(logical), kind="transport", detail="DNS returned no records")
        try:
            records = [ipaddress.ip_address(a) for a in addresses]
        except ValueError as exc:
            return FetchFailure(url=str(logical), kind="transport", detail=f"unparseable DNS record: {exc}")
        if not all(self._address_policy(record) for record in records):
            # A mixed record set is refused outright. Skipping just the bad
            # records would hand the attacker a knob for which one we use.
            return FetchFailure(url=str(logical), kind="blocked", detail="resolved to a blocked address")
        # The wire URL: one validated address from the validated list,
        # never re-derived. copy_with brackets IPv6 literals correctly.
        wire = logical.copy_with(host=addresses[0])
        host_header = _host_header(host, port, logical.scheme)
        extensions: dict[str, Any] = {"sni_hostname": host} if logical.scheme == "https" else {}
        # One shared client means one cookie jar. Clearing it before each round
        # stops a Set-Cookie from one logical host reaching another that only
        # shares its wire IP.
        self._client.cookies.clear()
        request = self._client.build_request("GET", wire, headers={"Host": host_header}, extensions=extensions)
        self.attempts += 1
        response: httpx.Response | None = None
        try:
            # The whole wire round (send plus body streaming) is bounded by the
            # crawl deadline recomputed here, after the politeness wait. httpx
            # read timeouts only fire on per-read inactivity, so a server
            # trickling one byte per interval slips past them. The deadline does not.
            async with asyncio.timeout(max(self.remaining_time(), 0.0)):
                response = await self._client.send(request, stream=True)
                if response.status_code in _REDIRECT_STATUSES:
                    return response, None
                body = bytearray()
                # aiter_bytes yields content-decoded bytes, so the cap counts
                # decoded size and a server that compresses despite our
                # identity request still aborts at the cap.
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > self.limits.body_cap:
                        return FetchFailure(
                            url=str(logical), kind="body_cap", detail=f"decoded body over {self.limits.body_cap} bytes"
                        )
                return response, bytes(body)
        except TimeoutError:
            return FetchFailure(url=str(logical), kind="deadline", detail="crawl deadline expired mid-response")
        except httpx.RemoteProtocolError as exc:
            message = str(exc)
            if "location" in message.lower():
                # httpx pre-parses the Location header even with redirects off,
                # and a malformed one raises here on send. That is a bad
                # redirect target, not a transport fault, so it is not retried.
                return FetchFailure(url=str(logical), kind="redirect", detail=f"unresolvable Location: {message}")
            return FetchFailure(url=str(logical), kind="transport", detail=message)
        except httpx.HTTPError as exc:
            return FetchFailure(url=str(logical), kind="transport", detail=str(exc))
        finally:
            if response is not None:
                await response.aclose()
            self._last_request[host] = time.monotonic()
