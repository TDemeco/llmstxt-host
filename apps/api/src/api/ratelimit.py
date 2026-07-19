"""Per-address request limiting for the write endpoints.

A pure ASGI middleware keys each write on the client address the reverse proxy
reports, counts it in a fixed window, and answers 429 once the window is full.
Reads are never limited. When no trustworthy address arrives the limiter falls
open and records the skip as an operator signal.
"""
import ipaddress
import logging
import math
import time
from collections.abc import Callable

from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from api.sites import ApiError

logger = logging.getLogger(__name__)


def client_key(header_value: str | None) -> str | None:
    # The address Caddy saw, already stripped of anything the client sent. None
    # means the header never arrived or did not parse, which the limiter reads
    # as "apply no limit" rather than "unknown client".
    if not header_value:
        return None
    raw = header_value.strip()
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        # An IPv4-mapped form like ::ffff:203.0.113.7 has an all-zero top /64, so
        # keying it as IPv6 would fold every IPv4 client into one bucket. Unwrap
        # to the real IPv4 address first, the way the fetcher does.
        addr = addr.ipv4_mapped
    if addr.version == 6:
        # One IPv6 allocation is a /64 or larger, so key the whole /64 or a
        # single machine could walk its own prefix past any limit.
        return str(ipaddress.ip_network(f"{addr}/64", strict=False).network_address)
    return str(addr)


class FixedWindowCounter:
    # Synchronous and holds no await, so under one API replica on one event loop
    # a check() runs to completion without interleaving another request's check.
    # Running more than one replica, or more than one event loop, moves the
    # limit to Postgres or the proxy (the documented per replica limitation),
    # so the counter never needs a lock.
    def __init__(
        self, *, limit: int, window_s: int, max_keys: int, clock: Callable[[], float]
    ) -> None:
        self._limit = limit
        self._window_s = window_s
        self._max_keys = max_keys
        self._clock = clock
        self._hits: dict[str, tuple[float, int]] = {}
        self._last_sweep = clock()
        self._cap_full_until = clock()

    def check(self, key: str) -> tuple[bool, int]:
        # Returns (allowed, retry_after_s). retry_after_s is meaningful only
        # when not allowed.
        now = self._clock()
        self._sweep(now)
        window_start, count = self._hits.get(key, (now, 0))
        if now - window_start >= self._window_s:
            window_start, count = now, 0
        if count == 0 and key not in self._hits and len(self._hits) >= self._max_keys:
            # At the key cap. A cached deadline lets a full map refuse a new key
            # cheaply between reaps: only once that deadline has passed, meaning
            # the soonest entry could have freed a slot, does this reap and
            # recheck before refusing for real. A refusal after the recheck means
            # max_keys distinct addresses are still live inside one window, an
            # attack, not an evaluation.
            if now < self._cap_full_until:
                # The cached deadline has not passed, so the map is still known
                # full. Refuse without touching the map at all, so an attacker
                # churning keys cannot force an O(max_keys) reap on the event
                # loop for every refused request.
                return False, max(1, math.ceil(self._cap_full_until - now))
            self._reap(now)
            if len(self._hits) >= self._max_keys:
                # Cache the exact time a slot frees, not the rounded retry, so a
                # new key is admitted the moment the oldest entry expires instead
                # of up to a second later.
                self._cap_full_until = self._soonest_free(now)
                return False, max(1, math.ceil(self._cap_full_until - now))
            # A slot freed, fall through and admit this key below.
        if count >= self._limit:
            return False, math.ceil(self._window_s - (now - window_start))
        self._hits[key] = (window_start, count + 1)
        return True, 0

    def _reap(self, now: float) -> None:
        self._last_sweep = now
        self._hits = {k: v for k, v in self._hits.items() if now - v[0] < self._window_s}

    def _sweep(self, now: float) -> None:
        # Gated by a cadence for the common path: rebuilding the map on every
        # hit once it passed a low water mark would turn the memory bound into
        # O(n) CPU per request, which an attacker churning keys could drive, so
        # the routine sweep runs at most once per window and only when the map
        # is large. The cap path above always reaps regardless of that cadence,
        # so a refusal is never issued against a map that is merely stale.
        if len(self._hits) >= self._max_keys // 2 and now - self._last_sweep >= self._window_s:
            self._reap(now)

    def _soonest_free(self, now: float) -> float:
        # Wall clock time the oldest window rolls and frees one slot. Returns now
        # for an empty map so the caller admits at once.
        if not self._hits:
            return now
        oldest = min(start for start, _ in self._hits.values())
        return oldest + self._window_s


class MissingHeaderSignal:
    """Counts write requests that arrived without a usable client address.

    A missing or unparseable Llms-Txt-Client-Ip means the limiter cannot key the
    request, so it applies no limit. That is expected while the proxy directive
    is still rolling out, but a sustained stream of it points at a proxy
    regression, so every occurrence is counted (readable on the health endpoint)
    while the log is throttled so the signal itself cannot flood. Absent and
    malformed are tracked apart, since a present but unparseable value and a
    missing header point at different misconfigurations.
    """

    _THROTTLE_S = 60.0

    def __init__(self) -> None:
        self.absent = 0
        self.malformed = 0
        self._last_log: float | None = None

    def record(self, *, present: bool, now: float) -> None:
        if present:
            self.malformed += 1
        else:
            self.absent += 1
        if self._last_log is None or now - self._last_log >= self._THROTTLE_S:
            self._last_log = now
            logger.warning(
                "write request without a usable client address "
                "(absent=%d malformed=%d), applying no limit",
                self.absent,
                self.malformed,
            )


# The proxy overwrites this header on every request, so the app trusts it and
# rejects anything the client sends under any forwarding header.
_CLIENT_IP_HEADER = b"llms-txt-client-ip"
_RATE_LIMITED_MESSAGE = "Too many requests from your address, try again later."


def _is_limited_write(scope: Scope) -> bool:
    if scope.get("method") != "POST":
        return False
    path = scope.get("path", "")
    return path == "/api/sites" or _is_check_path(path)


def _is_check_path(path: str) -> bool:
    # POST /api/sites/{host}/check, where {host} is one path segment. The submit
    # path and every read path must fall through.
    prefix, suffix = "/api/sites/", "/check"
    if not path.startswith(prefix) or not path.endswith(suffix):
        return False
    host = path[len(prefix) : -len(suffix)]
    return bool(host) and "/" not in host


def _header_value(scope: Scope, name: bytes) -> str | None:
    # Take the last match, not the first. The proxy overwrites this header so it
    # sends exactly one value, but if it were ever misconfigured to append, its
    # value lands after any client forged one, so the last match is the trusted
    # one.
    found: str | None = None
    for key, value in scope["headers"]:
        if key.lower() == name:
            found = str(value.decode("latin-1"))
    return found


async def _send_429(scope: Scope, receive: Receive, send: Send, retry_after: int) -> None:
    # Build the body through the same ApiError shape the endpoints use, so the
    # web copy treats a 429 as one more submit error reason. JSONResponse is
    # itself an ASGI app, so let it write the messages rather than hand-rolling
    # them.
    response = JSONResponse(
        status_code=429,
        content=ApiError(reason="rate_limited", message=_RATE_LIMITED_MESSAGE).model_dump(),
        headers={"Retry-After": str(retry_after)},
    )
    await response(scope, receive, send)


class RateLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _is_limited_write(scope):
            await self._app(scope, receive, send)
            return
        state = scope["app"].state
        counter = getattr(state, "rate_limit_counter", None)
        skips = getattr(state, "rate_limit_skips", None)
        if counter is None:
            # No counter built (the app started without its lifespan), so fall
            # open rather than reject every write.
            await self._app(scope, receive, send)
            return
        header = _header_value(scope, _CLIENT_IP_HEADER)
        key = client_key(header)
        if key is None:
            # No trustworthy client address, so apply no limit and record it as
            # an operator signal. The counter counts every occurrence while the
            # log is throttled, or a proxy regression that dropped the header on
            # every request would turn the log into a flood.
            if skips is not None:
                skips.record(present=bool(header), now=time.monotonic())
            await self._app(scope, receive, send)
            return
        allowed, retry_after = counter.check(key)
        if allowed:
            await self._app(scope, receive, send)
            return
        await _send_429(scope, receive, send, retry_after)
