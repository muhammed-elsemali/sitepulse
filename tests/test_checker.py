"""Tests for the checker: error kinds, retry, canary, unknown and sleep detection.

No real network: every request goes to an httpx.MockTransport.
"""

import asyncio
import logging
import socket

import httpx
import pytest

from app import metrics
from app.checker import Canary, MonitorState, Site, check_site, classify_error, run_checker

SITE = "https://site.test/"
CANARY = "https://canary.test/"


def dns_error(request: httpx.Request) -> httpx.ConnectError:
    """What httpx raises when a name cannot be resolved (cause: socket.gaierror)."""
    try:
        raise socket.gaierror(-3, "Temporary failure in name resolution")
    except socket.gaierror as cause:
        error = httpx.ConnectError("[Errno -3] Temporary failure in name resolution",
                                   request=request)
        error.__cause__ = cause
        return error


FAILURES = {
    "dns": dns_error,
    "connect": lambda request: httpx.ConnectError("All connection attempts failed",
                                                  request=request),
    "timeout": lambda request: httpx.ConnectTimeout("timed out", request=request),
}


class FakeWeb:
    """A fake internet. `answers[host]` is a list of answers used in order
    (the last one repeats): an int is an HTTP status, a str is a failure kind."""

    def __init__(self, **answers):
        self.answers = {host.replace("_", "."): list(a) for host, a in answers.items()}
        self.calls: dict[str, int] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self.calls[host] = self.calls.get(host, 0) + 1
        queue = self.answers[host]
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, str):
            raise FAILURES[answer](request)
        return httpx.Response(answer)


async def no_sleep(seconds: float) -> None:
    return None


def run_check(web: FakeWeb, canary_url: str | None = CANARY, name: str = "fake") -> Site:
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(web.handler)) as client:
            site = Site(id=1, name=name, url=SITE)
            canary = Canary(client, canary_url, timeout=1)
            return await check_site(client, site, timeout=1, slow_threshold=1,
                                    canary=canary, retry_delay=0, sleep=no_sleep)
    return asyncio.run(go())


# ------------------------------------------------------------ error kinds
@pytest.mark.parametrize("kind", ["dns", "connect", "timeout"])
def test_network_errors_are_classified(kind):
    request = httpx.Request("GET", SITE)
    assert classify_error(FAILURES[kind](request)) == kind


def test_dns_error_is_found_through_the_whole_cause_chain():
    # Real chain: httpx.ConnectError <- httpcore.ConnectError <- socket.gaierror
    request = httpx.Request("GET", SITE)
    middle = RuntimeError("httpcore.ConnectError")
    middle.__cause__ = socket.gaierror(-2, "Name or service not known")
    error = httpx.ConnectError("name error", request=request)
    error.__cause__ = middle
    assert classify_error(error) == "dns"


@pytest.mark.parametrize("kind", ["dns", "connect", "timeout"])
def test_stored_error_kind_for_network_errors(kind):
    site = run_check(FakeWeb(site_test=[kind], canary_test=[200]))
    assert (site.status, site.error_kind, site.status_code) == ("down", kind, None)


def test_http_error_kind():
    site = run_check(FakeWeb(site_test=[500]))
    assert (site.status, site.error_kind, site.status_code) == ("down", "http", 500)


def test_success_has_no_error_kind():
    site = run_check(FakeWeb(site_test=[200]))
    assert (site.status, site.error_kind) == ("up", None)


# ------------------------------------------------------------------ retry
def test_failure_then_success_on_retry_is_up():
    web = FakeWeb(site_test=["timeout", 200], canary_test=[200])
    site = run_check(web)
    assert site.status == "up"
    assert web.calls == {"site.test": 2}               # retried once, canary not needed
    assert (site.checks, site.failures) == (1, 0)


def test_retry_waits_two_seconds_by_default():
    waits = []

    async def record(seconds):
        waits.append(seconds)

    async def go():
        web = FakeWeb(site_test=[503])
        async with httpx.AsyncClient(transport=httpx.MockTransport(web.handler)) as client:
            await check_site(client, Site(1, "fake", SITE), 1, 1, sleep=record)
    asyncio.run(go())
    assert waits == [2.0]


def test_retries_of_one_site_do_not_block_the_others():
    """A failing site waits before its retry; a healthy site finishes meanwhile."""
    finished = []

    async def go():
        web = FakeWeb(**{"bad.test": [503], "good.test": [200]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(web.handler)) as client:
            async def one(site):
                await check_site(client, site, 1, 1, retry_delay=0.2)
                finished.append(site.name)
            await asyncio.gather(one(Site(1, "bad", "https://bad.test/")),
                                 one(Site(2, "good", "https://good.test/")))
    asyncio.run(go())
    assert finished == ["good", "bad"]


# ----------------------------------------------------------------- canary
def test_site_fails_and_canary_fails_is_unknown():
    web = FakeWeb(site_test=["dns"], canary_test=["dns"])
    site = run_check(web, name="canary-unknown")
    assert site.status == "unknown"
    assert site.error_kind == "dns"
    assert (site.checks, site.failures) == (0, 0)       # not counted, not a failure
    assert web.calls["canary.test"] == 1


def test_site_fails_and_canary_ok_is_down():
    web = FakeWeb(site_test=["connect"], canary_test=[200])
    site = run_check(web)
    assert site.status == "down"
    assert (site.checks, site.failures) == (1, 1)
    assert web.calls["canary.test"] == 1


def test_canary_answering_with_an_error_page_still_proves_the_network_works():
    site = run_check(FakeWeb(site_test=["timeout"], canary_test=[503]))
    assert site.status == "down"


def test_http_500_is_down_without_asking_the_canary():
    web = FakeWeb(site_test=[500], canary_test=["dns"])
    site = run_check(web)
    assert site.status == "down"
    assert "canary.test" not in web.calls


def test_canary_is_checked_once_per_round_and_shared():
    web = FakeWeb(**{"a.test": ["dns"], "b.test": ["dns"], "canary.test": ["dns"]})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(web.handler)) as client:
            canary = Canary(client, CANARY, timeout=1)
            sites = [Site(1, "a", "https://a.test/"), Site(2, "b", "https://b.test/")]
            await asyncio.gather(*(check_site(client, s, 1, 1, canary, 0, no_sleep)
                                   for s in sites))
            return sites
    sites = asyncio.run(go())
    assert [s.status for s in sites] == ["unknown", "unknown"]
    assert web.calls["canary.test"] == 1


def test_unknown_does_not_touch_site_up_metric():
    gauge = metrics.SITE_UP.labels("metric-site")
    run_check(FakeWeb(site_test=[200]), name="metric-site")
    assert gauge._value.get() == 1
    run_check(FakeWeb(site_test=["timeout"], canary_test=["timeout"]), name="metric-site")
    assert gauge._value.get() == 1                      # still the last known value
    run_check(FakeWeb(site_test=["timeout"], canary_test=[200]), name="metric-site")
    assert gauge._value.get() == 0


def test_canary_failure_is_logged_as_monitor_offline(caplog):
    with caplog.at_level(logging.WARNING, logger="sitepulse.checker"):
        run_check(FakeWeb(site_test=["dns"], canary_test=["dns"]))
    offline = [r for r in caplog.records if getattr(r, "event", None) == "monitor_offline"]
    assert len(offline) == 1 and offline[0].getMessage() == "Monitor has no network"


# ------------------------------------------------------- loop and sleep
class FakeTime:
    """Fake monotonic and wall clocks. sleep() moves both forward."""

    def __init__(self):
        self.mono, self.wall = 1000.0, 1_800_000_000.0
        self.sleeps: list[float] = []
        self.host_sleep = 0.0      # extra wall-clock seconds added to the next sleep()

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(round(seconds, 3))
        self.mono += seconds
        self.wall += seconds + self.host_sleep
        self.host_sleep = 0.0


def run_loop(fake: FakeTime, rounds: int, on_round=None, sites=None, **kwargs):
    monitor = MonitorState()

    async def go():
        web = FakeWeb(site_test=[200])
        async with httpx.AsyncClient(transport=httpx.MockTransport(web.handler)) as client:
            async def saved(site):
                if on_round:
                    on_round(fake)
            await run_checker(sites if sites is not None else {1: Site(1, "s", SITE)},
                              interval=10, timeout=1, slow_threshold=1, on_check=saved,
                              client=client, clock=lambda: fake.mono,
                              wall_clock=lambda: fake.wall, sleep=fake.sleep,
                              max_rounds=rounds, monitor=monitor, **kwargs)
    asyncio.run(go())
    return monitor


def test_rounds_run_on_a_fixed_clock():
    fake = FakeTime()
    # every round "takes" 3 seconds, so the loop must sleep only the 7 that are left
    run_loop(fake, rounds=3, on_round=lambda f: setattr(f, "mono", f.mono + 3))
    assert fake.sleeps == [7.0, 7.0]


def test_long_gap_is_detected_and_followed_by_a_grace_wait(caplog):
    fake = FakeTime()
    rounds = []

    def on_round(f):
        rounds.append(f.wall)
        if len(rounds) == 1:
            # The host sleeps during the next wait: only the wall clock jumps
            # (in a paused VM the monotonic clock can stand still).
            f.host_sleep = 600

    with caplog.at_level(logging.WARNING, logger="sitepulse.checker"):
        run_loop(fake, rounds=2, on_round=on_round, resume_grace=30)

    resumed = [r for r in caplog.records if getattr(r, "event", None) == "monitor_resumed"]
    assert len(resumed) == 1
    assert resumed[0].getMessage() == "Monitor resumed after 610 seconds"
    assert fake.sleeps == [10.0, 30.0]          # the normal wait, then the grace wait


def test_no_grace_wait_without_a_gap(caplog):
    fake = FakeTime()
    with caplog.at_level(logging.WARNING, logger="sitepulse.checker"):
        run_loop(fake, rounds=3)
    assert not [r for r in caplog.records if getattr(r, "event", None) == "monitor_resumed"]
    assert fake.sleeps == [10.0, 10.0]


def test_monitor_last_round_is_set_after_a_round():
    monitor = run_loop(FakeTime(), rounds=1, sites={})
    assert monitor.last_round_at is not None
