import logging
from contextlib import asynccontextmanager

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from api.ratelimit import (
    _CLIENT_IP_HEADER,
    _header_value,
    FixedWindowCounter,
    MissingHeaderSignal,
    RateLimitMiddleware,
    client_key,
)


class FakeClock:
    """A clock the counter tests drive by hand, so no test waits on wall time."""

    def __init__(self, start: float = 0.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


# --- client_key -------------------------------------------------------------

@pytest.mark.parametrize(
    "value,expected",
    [
        ("203.0.113.7", "203.0.113.7"),
        ("  203.0.113.7  ", "203.0.113.7"),
        (None, None),
        ("", None),
        ("   ", None),
        ("not-an-ip", None),
        ("999.999.999.999", None),
    ],
)
def test_client_key_ipv4_and_invalid(value, expected):
    assert client_key(value) == expected


def test_client_key_ipv6_same_64_shares_one_key():
    low = client_key("2001:db8:abcd:1234::1")
    high = client_key("2001:db8:abcd:1234:ffff:ffff:ffff:ffff")
    assert low == high == "2001:db8:abcd:1234::"


def test_client_key_ipv6_different_64_differ():
    assert client_key("2001:db8:abcd:1234::1") != client_key("2001:db8:abcd:5678::1")


def test_client_key_ipv4_mapped_keys_as_plain_ipv4():
    # ::ffff:1.2.3.4 has an all-zero top /64. Without unwrapping, every mapped
    # IPv4 client would fold into the single "::" key and share one budget.
    assert client_key("::ffff:1.2.3.4") == client_key("1.2.3.4") == "1.2.3.4"


def test_client_key_ipv4_mapped_addresses_differ():
    assert client_key("::ffff:1.2.3.4") != client_key("::ffff:5.6.7.8")


# --- FixedWindowCounter -----------------------------------------------------

def make_counter(*, limit=3, window_s=100, max_keys=100, clock=None):
    clock = clock if clock is not None else FakeClock(0)
    return FixedWindowCounter(limit=limit, window_s=window_s, max_keys=max_keys, clock=clock)


def test_count_trips_at_exactly_the_limit():
    counter = make_counter(limit=3)
    assert [counter.check("a")[0] for _ in range(3)] == [True, True, True]
    assert counter.check("a")[0] is False


def test_window_rolls_and_resets():
    clock = FakeClock(0)
    counter = make_counter(limit=1, window_s=100, clock=clock)
    assert counter.check("a")[0] is True
    assert counter.check("a")[0] is False
    clock.advance(100)
    assert counter.check("a")[0] is True
    assert counter.check("a")[0] is False


def test_retry_after_shrinks_and_never_overshoots():
    clock = FakeClock(0)
    counter = make_counter(limit=2, window_s=100, clock=clock)
    counter.check("a")
    counter.check("a")
    allowed, first = counter.check("a")
    assert allowed is False
    assert first == 100
    clock.advance(40)
    _, second = counter.check("a")
    # Real wait is 60.0, so ceil stays 60 rather than the 61 an int()+1 would give.
    assert second == 60
    clock.advance(59.5)
    _, third = counter.check("a")
    # Half a second left rounds up to 1, never down to 0.
    assert third == 1


def test_existing_key_at_cap_keeps_counting():
    counter = make_counter(limit=3, max_keys=1)
    assert counter.check("a")[0] is True
    assert counter.check("a")[0] is True
    assert counter.check("a")[0] is True
    # a hit its own limit, not the cap.
    assert counter.check("a")[0] is False
    # a brand-new key against the full live map is refused.
    assert counter.check("b")[0] is False


def test_keys_are_independent():
    counter = make_counter(limit=1)
    assert counter.check("a")[0] is True
    assert counter.check("b")[0] is True
    assert counter.check("a")[0] is False
    assert counter.check("b")[0] is False


def test_routine_sweep_runs_at_most_once_per_window():
    clock = FakeClock(0)
    counter = make_counter(limit=5, window_s=100, max_keys=6, clock=clock)  # low water mark is 3
    for name in ("a", "b", "c"):
        counter.check(name)
    clock.advance(100)  # the first trio has fully rolled, so a sweep is now due
    for name in ("x", "y", "z"):
        counter.check(name)
    # The rolled trio was reaped, the fresh trio kept.
    assert set(counter._hits) == {"x", "y", "z"}
    swept_at = counter._last_sweep
    clock.advance(1)
    counter.check("w")  # map still above the low water mark, but the window has not passed
    assert counter._last_sweep == swept_at
    assert "w" in counter._hits


def test_at_cap_all_expired_admits_a_new_key():
    clock = FakeClock(0)
    counter = make_counter(limit=5, window_s=100, max_keys=2, clock=clock)
    assert counter.check("a")[0] is True
    assert counter.check("b")[0] is True  # map full
    clock.advance(100)  # both windows have rolled
    assert counter.check("c")[0] is True


def test_at_cap_force_reap_ignores_the_sweep_cadence():
    # Entries have expired but the routine sweep is not due (it ran a moment
    # ago). Without the cap path forcing a reap here, a new key would be locked
    # out for most of a window, so this pins that the cap path reaps regardless
    # of the sweep cadence.
    clock = FakeClock(0)
    counter = make_counter(limit=5, window_s=100, max_keys=2, clock=clock)
    counter.check("a")
    counter.check("b")
    clock.advance(101)  # a and b have rolled
    counter._last_sweep = clock()  # a sweep just ran, so the routine sweep stays gated
    assert counter.check("c")[0] is True


def test_at_cap_all_live_refuses_with_a_sub_window_retry():
    clock = FakeClock(0)
    counter = make_counter(limit=5, window_s=100, max_keys=2, clock=clock)
    counter.check("a")  # window starts at 0
    clock.advance(10)
    counter.check("b")  # window starts at 10
    clock.advance(10)  # now 20, both still live
    allowed, retry = counter.check("c")
    assert allowed is False
    # Honest wait is until the oldest window (a) rolls: 100 - 20, under a window.
    assert retry == 80


def test_at_cap_cache_admits_after_soonest_entry_expires():
    # The cache refuses cheaply between reaps, but once the soonest slot could
    # free (now past the cached deadline) the cap path reaps and admits again, so
    # the cache never permanently locks out new clients.
    clock = FakeClock(0)
    counter = make_counter(limit=5, window_s=100, max_keys=2, clock=clock)
    counter.check("a")
    counter.check("b")  # map full, both live
    assert counter.check("c")[0] is False  # confirms full, caches the wait to t=100
    clock.advance(101)  # a and b have rolled
    counter._last_sweep = clock()  # keep the routine sweep gated
    assert counter.check("d")[0] is True  # cache expired, cap path reaps and admits


def test_at_cap_cache_deadline_tracks_the_precise_expiry():
    # The cached deadline is the oldest entry's exact expiry, not the rounded
    # retry, so a new key is admitted the instant that slot frees rather than up
    # to a second later.
    clock = FakeClock(0.1)
    counter = make_counter(limit=5, window_s=10, max_keys=1, clock=clock)
    counter.check("a")  # window starts at 0.1, frees at 10.1
    clock.advance(0.9)  # now 1.0, the map is full and a is still live
    assert counter.check("b")[0] is False  # caches the deadline to 10.1, not 11.0
    clock.advance(9.2)  # now 10.2, a expired a tenth of a second ago
    counter._last_sweep = clock()  # keep the routine sweep gated
    assert counter.check("b")[0] is True  # admitted at the real expiry, not a second later


def test_at_cap_live_map_reaps_at_most_once_across_refusals(monkeypatch):
    # An attacker churning keys at the cap must not force a full rebuild per
    # request. The first unseen key confirms full and reaps once, the rest are
    # refused from the cache.
    clock = FakeClock(0)
    counter = make_counter(limit=5, window_s=100, max_keys=2, clock=clock)
    counter.check("a")
    counter.check("b")  # map full, both live
    calls = 0
    real_reap = counter._reap

    def counting_reap(now):
        nonlocal calls
        calls += 1
        real_reap(now)

    monkeypatch.setattr(counter, "_reap", counting_reap)
    retries = []
    for i in range(10):
        allowed, retry = counter.check(f"x{i}")
        assert allowed is False
        retries.append(retry)
        clock.advance(1)
    assert calls == 1
    # retry_after shrinks as the cached deadline nears, proving no rebuild reset it.
    assert retries == sorted(retries, reverse=True)


# --- _header_value ----------------------------------------------------------

def test_header_value_returns_the_last_match():
    # If a proxy were misconfigured to append rather than overwrite, a client
    # forged value would arrive first and the proxy's after it. Keeping the last
    # match means the trusted value wins.
    scope = {
        "headers": [
            (b"llms-txt-client-ip", b"1.1.1.1"),
            (b"llms-txt-client-ip", b"203.0.113.7"),
        ]
    }
    assert _header_value(scope, _CLIENT_IP_HEADER) == "203.0.113.7"


# --- MissingHeaderSignal ----------------------------------------------------

def test_missing_header_signal_counts_absent_and_malformed_apart():
    signal = MissingHeaderSignal()
    signal.record(present=False, now=0.0)
    signal.record(present=True, now=0.1)
    signal.record(present=False, now=0.2)
    assert signal.absent == 2
    assert signal.malformed == 1


def test_missing_header_signal_logs_first_then_throttles(caplog):
    # Running the migrations earlier in the suite disables every logger the
    # alembic config did not name, so re-enable this one before asserting.
    logging.getLogger("api.ratelimit").disabled = False
    signal = MissingHeaderSignal()
    with caplog.at_level(logging.WARNING, logger="api.ratelimit"):
        signal.record(present=False, now=0.0)  # first occurrence logs
        signal.record(present=False, now=10.0)  # inside the throttle window, no log
        signal.record(present=False, now=61.0)  # past the window, logs again
    warnings = [rec for rec in caplog.records if rec.levelno == logging.WARNING]
    assert len(warnings) == 2


# --- middleware over a minimal app ------------------------------------------
# The submit path, the check path, and a read path over a stand-in app, so the
# limiter is exercised without the database or the probe. The real app wiring is
# pinned separately in test_sites_api.py.

async def _ok(request):
    return PlainTextResponse("ok")


def build_app(*, counter=None, skips=None):
    app = Starlette(
        routes=[
            Route("/api/sites", _ok, methods=["POST"]),
            Route("/api/sites/{host}/check", _ok, methods=["POST"]),
            Route("/api/sites/{host}", _ok, methods=["GET"]),
        ]
    )
    app.add_middleware(RateLimitMiddleware)
    if counter is not None:
        app.state.rate_limit_counter = counter
    if skips is not None:
        app.state.rate_limit_skips = skips
    return app


@asynccontextmanager
async def client_for(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        yield client


HEADER = {"Llms-Txt-Client-Ip": "203.0.113.7"}


async def test_submit_under_limit_passes_then_429():
    counter = make_counter(limit=2, window_s=100)
    app = build_app(counter=counter, skips=MissingHeaderSignal())
    async with client_for(app) as client:
        assert (await client.post("/api/sites", headers=HEADER)).status_code == 200
        assert (await client.post("/api/sites", headers=HEADER)).status_code == 200
        third = await client.post("/api/sites", headers=HEADER)
    assert third.status_code == 429
    assert third.headers["retry-after"] == "100"
    body = third.json()
    assert set(body) == {"reason", "message"}
    assert body["reason"] == "rate_limited"


async def test_check_path_is_limited_too():
    counter = make_counter(limit=1, window_s=100)
    app = build_app(counter=counter, skips=MissingHeaderSignal())
    async with client_for(app) as client:
        first = await client.post("/api/sites/example.com/check", headers=HEADER)
        second = await client.post("/api/sites/example.com/check", headers=HEADER)
    assert first.status_code == 200
    assert second.status_code == 429


async def test_reads_are_never_limited():
    counter = make_counter(limit=1, window_s=100)
    app = build_app(counter=counter, skips=MissingHeaderSignal())
    async with client_for(app) as client:
        for _ in range(5):
            response = await client.get("/api/sites/example.com", headers=HEADER)
            assert response.status_code == 200


async def test_spoofed_forwarded_for_is_ignored():
    # Only Llms-Txt-Client-Ip is trusted. An X-Forwarded-For value the caller set
    # must not key the limiter, which is why the proxy has to overwrite the
    # trusted one.
    counter = make_counter(limit=1, window_s=100)
    skips = MissingHeaderSignal()
    app = build_app(counter=counter, skips=skips)
    async with client_for(app) as client:
        first = await client.post("/api/sites", headers={"X-Forwarded-For": "203.0.113.7"})
        second = await client.post("/api/sites", headers={"X-Forwarded-For": "203.0.113.7"})
    assert first.status_code == 200
    assert second.status_code == 200
    # No trusted header, so both counted as absent skips, never keyed.
    assert skips.absent == 2
    assert skips.malformed == 0


async def test_client_supplied_client_ip_is_keyed_as_given():
    # A value reaching the app is keyed as-is, documenting why the proxy must
    # set the header rather than append to it: without that overwrite a caller
    # could forge it.
    counter = make_counter(limit=1, window_s=100)
    app = build_app(counter=counter, skips=MissingHeaderSignal())
    async with client_for(app) as client:
        header = {"Llms-Txt-Client-Ip": "198.51.100.9"}
        assert (await client.post("/api/sites", headers=header)).status_code == 200
        assert (await client.post("/api/sites", headers=header)).status_code == 429


async def test_two_ipv6_in_one_64_share_the_budget():
    counter = make_counter(limit=1, window_s=100)
    app = build_app(counter=counter, skips=MissingHeaderSignal())
    async with client_for(app) as client:
        first = await client.post(
            "/api/sites", headers={"Llms-Txt-Client-Ip": "2001:db8:abcd:1234::1"}
        )
        second = await client.post(
            "/api/sites", headers={"Llms-Txt-Client-Ip": "2001:db8:abcd:1234::2"}
        )
    assert first.status_code == 200
    assert second.status_code == 429


async def test_absent_header_not_limited_and_records_skip():
    counter = make_counter(limit=1, window_s=100)
    skips = MissingHeaderSignal()
    app = build_app(counter=counter, skips=skips)
    async with client_for(app) as client:
        for _ in range(5):
            assert (await client.post("/api/sites")).status_code == 200
    # Every occurrence counted, not just the logged one.
    assert skips.absent == 5
    assert skips.malformed == 0


async def test_malformed_header_counted_as_malformed():
    counter = make_counter(limit=1, window_s=100)
    skips = MissingHeaderSignal()
    app = build_app(counter=counter, skips=skips)
    async with client_for(app) as client:
        assert (await client.post("/api/sites")).status_code == 200
        response = await client.post("/api/sites", headers={"Llms-Txt-Client-Ip": "garbage"})
        assert response.status_code == 200
    assert skips.absent == 1
    assert skips.malformed == 1


async def test_missing_counter_falls_open():
    # The app started without its lifespan, so no counter exists. Writes pass.
    app = build_app(counter=None, skips=None)
    async with client_for(app) as client:
        for _ in range(3):
            assert (await client.post("/api/sites", headers=HEADER)).status_code == 200
