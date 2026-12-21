import asyncio

import pytest

import myhttp

from myhttp import RateLimiter, Req, TryLater, current_reservation


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def limiter(clock: FakeClock) -> RateLimiter:
    return RateLimiter(one_per=2, clock=clock)


def test_first_request_goes_now(limiter: RateLimiter) -> None:
    assert limiter.should_wait("a") is None


def test_requests_are_spaced_out(limiter: RateLimiter, clock: FakeClock) -> None:
    assert limiter.should_wait("a") is None
    res1 = limiter.should_wait("a")
    res2 = limiter.should_wait("a")
    assert res1 is not None and res2 is not None
    assert res1.when == clock.now + 2
    assert res2.when == clock.now + 4


def test_resources_are_independent(limiter: RateLimiter) -> None:
    assert limiter.should_wait("a") is None
    assert limiter.should_wait("b") is None


def test_held_slot_beats_a_newcomer(limiter: RateLimiter, clock: FakeClock) -> None:
    assert limiter.should_wait("a") is None
    held = limiter.should_wait("a")
    assert held is not None
    clock.now = held.when
    # A request with no reservation shows up at the held slot's time: it has
    # to wait, and the holder still goes.
    newcomer = limiter.should_wait("a")
    assert newcomer is not None and newcomer.when > held.when
    assert limiter.should_wait("a", held) is None


def test_late_holder_still_goes(limiter: RateLimiter, clock: FakeClock) -> None:
    assert limiter.should_wait("a") is None
    held = limiter.should_wait("a")
    assert held is not None
    clock.now = held.when + 5
    assert limiter.should_wait("a", held) is None


def test_early_holder_keeps_its_slot(limiter: RateLimiter, clock: FakeClock) -> None:
    assert limiter.should_wait("a") is None
    held = limiter.should_wait("a")
    assert held is not None
    clock.now = held.when - 0.001
    assert limiter.should_wait("a", held) == held
    # Asking again with the slot didn't push anyone else back.
    later = limiter.should_wait("a")
    assert later is not None and later.when == held.when + 2


def test_retries_dont_push_out_the_queue(
    limiter: RateLimiter, clock: FakeClock
) -> None:
    # Many requests each retried many times: the slots only reflect the
    # number of requests, not the number of retries.
    start = clock.now
    assert limiter.should_wait("a") is None
    held = [limiter.should_wait("a") for _ in range(5)]
    for _ in range(10):
        clock.now += 0.1
        for h in held:
            assert limiter.should_wait("a", h) == h
    last = limiter.should_wait("a")
    assert last is not None and last.when == start + 12


def test_reservation_for_another_resource_is_ignored(
    limiter: RateLimiter, clock: FakeClock
) -> None:
    assert limiter.should_wait("a") is None
    held = limiter.should_wait("a")
    assert limiter.should_wait("b", held) is None


def test_req_retries_with_its_reservation(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    monkeypatch.setattr(myhttp, "limiter", RateLimiter(one_per=2, clock=clock))
    myhttp.limiter.should_wait("127.0.0.1")

    async def get_twice() -> None:
        with pytest.raises(TryLater) as exc1:
            await Req("http://127.0.0.1/").get()
        held = exc1.value.reservation
        assert held is not None
        current_reservation.set(held)
        with pytest.raises(TryLater) as exc2:
            await Req("http://127.0.0.1/").get()
        assert exc2.value.reservation == held

    asyncio.run(get_twice())
