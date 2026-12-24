import asyncio
import gzip
import ipaddress
import logging

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

from aiohttp import web

import myhttp

from myhttp import (
    RateLimiter,
    Req,
    Resp,
    TooBig,
    TryLater,
    current_reservation,
    limit_key,
    load_cloudflare_nets,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def empty_ip_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(myhttp, "ip_cache", {})


@pytest.fixture(autouse=True)
def cloudflare_nets(monkeypatch: pytest.MonkeyPatch) -> None:
    nets = ["104.16.0.0/13", "104.24.0.0/14", "172.64.0.0/13"]
    monkeypatch.setattr(
        myhttp, "cloudflare_nets", [ipaddress.IPv4Network(net) for net in nets]
    )


@pytest.fixture(autouse=True)
def timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(myhttp, "TIMEOUT", 30)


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


def test_slower_resource(limiter: RateLimiter, clock: FakeClock) -> None:
    assert limiter.should_wait("a", one_per=5) is None
    res = limiter.should_wait("a", one_per=5)
    assert res is not None and res.when == clock.now + 5
    assert limiter.should_wait("b") is None
    res = limiter.should_wait("b")
    assert res is not None and res.when == clock.now + 2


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


def test_overdue_holders_all_go(limiter: RateLimiter, clock: FakeClock) -> None:
    assert limiter.should_wait("a") is None
    held = [limiter.should_wait("a") for _ in range(4)]
    # All the holders come back late, at about the same time: none of them
    # should be sent away again.
    clock.now = held[-1].when + 0.1
    for h in held:
        assert limiter.should_wait("a", h) is None


def test_newcomer_waits_after_late_holder(
    limiter: RateLimiter, clock: FakeClock
) -> None:
    assert limiter.should_wait("a") is None
    held = limiter.should_wait("a")
    assert held is not None
    clock.now = held.when + 10
    assert limiter.should_wait("a", held) is None
    newcomer = limiter.should_wait("a")
    assert newcomer is not None and newcomer.when == clock.now + 2


def test_retry_keeps_reservation_when_dns_changes(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    answers = iter(["10.0.0.1", "10.0.0.2", "10.0.0.3"])

    async def fake_resolve(host: str) -> str:
        return next(answers)

    monkeypatch.setattr(myhttp, "resolve", fake_resolve)
    monkeypatch.setattr(myhttp, "limiter", RateLimiter(one_per=2, clock=clock))
    myhttp.limiter.should_wait("10.0.0.1")

    async def get_twice() -> None:
        with pytest.raises(TryLater) as exc1:
            await Req("http://example.com/").get()
        held = exc1.value.reservation
        assert held is not None
        current_reservation.set(held)
        with pytest.raises(TryLater) as exc2:
            await Req("http://example.com/").get()
        assert exc2.value.reservation == held

    asyncio.run(get_twice())


@pytest.mark.parametrize(
    "path, content_type, filename_end",
    [
        ("/finger?resource=acct:me@example.ee", "application/jrd+json", "_ee.json"),
        ("/finger?resource=acct:me@example.ee", "application/x-unknown", "_ee.dat"),
        ("/thing", "application/xml", "_thing.xml"),
        ("/thing", "application/x-unknown+xml", "_thing.xml"),
        ("/thing", "application/x-unknown+zip", "_thing.zip"),
        ("/thing", "application/x-unknown+huh", "_thing.dat"),
        ("/finger", "application/x-unknown", "_finger.dat"),
        ("/thing.xyz?a=b.com", "application/x-unknown", "_com.xyz"),
        ("/page", "text/html", "_page.html"),
    ],
)
def test_saved_extension_and_redirect_log(
    path: str,
    content_type: str,
    filename_end: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(myhttp, "limiter", RateLimiter(one_per=0))
    monkeypatch.chdir(tmp_path)
    Path("data").mkdir()
    caplog.set_level(logging.INFO, logger="fetch")

    async def handle(request: web.Request) -> web.Response:
        if request.path == "/start":
            raise web.HTTPFound(path)
        return web.Response(body=b"hello", content_type=content_type)

    async def fetch() -> tuple[str, str]:
        app = web.Application()
        app.router.add_get("/{tail:.*}", handle)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            root = f"http://127.0.0.1:{runner.addresses[0][1]}"
            direct = await Req(root + path).get()
            redirected = await Req(root + "/start").get()
        finally:
            await runner.cleanup()
        assert direct is not None and redirected is not None
        assert direct.path == redirected.path
        return root, redirected.url

    root, final_url = asyncio.run(fetch())

    [saved] = Path("data").iterdir()
    assert saved.name.endswith(filename_end)
    fetches = [m for m in caplog.messages if m.startswith("Fetch ")]
    assert len(fetches) == 2
    assert "->" not in fetches[0]
    assert fetches[1] == f"Fetch {root}/start (127.0.0.1) -> {final_url}, status=200"


@pytest.mark.parametrize(
    "host1, host2, ip, shared",
    [
        # Cloudflare: unrelated domains are separate, subdomains aren't.
        ("one.com", "two.com", "172.64.80.1", False),
        ("a.bearblog.dev", "b.bearblog.dev", "172.67.71.181", True),
        # Anywhere else, the same IP is the same server.
        ("one.com", "two.com", "23.143.32.72", True),
    ],
)
def test_which_hosts_share_a_limit(
    host1: str, host2: str, ip: str, shared: bool
) -> None:
    assert (limit_key(host1, ip) == limit_key(host2, ip)) == shared


def test_one_cloudflare_domain_is_limited_across_ips(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    async def fake_resolve(host: str) -> str:
        return "104.26.12.56"

    monkeypatch.setattr(myhttp, "resolve", fake_resolve)
    monkeypatch.setattr(myhttp, "limiter", RateLimiter(one_per=2, clock=clock))
    myhttp.limiter.should_wait(limit_key("a.bearblog.dev", "172.67.71.181"))

    async def get() -> None:
        with pytest.raises(TryLater):
            await Req("https://b.bearblog.dev/").get()

    asyncio.run(get())


def fake_response(monkeypatch: pytest.MonkeyPatch, content: bytes | None) -> None:
    async def fake_get(req: Req) -> Resp | None:
        if content is None:
            return None
        http_resp: Any = SimpleNamespace(url=req.url, headers={}, charset=None)
        return Resp(http_resp, content)

    monkeypatch.setattr(Req, "get", fake_get)


def test_cloudflare_ranges_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_response(monkeypatch, b"10.1.0.0/16\n10.2.0.0/16")
    asyncio.run(load_cloudflare_nets())
    assert limit_key("one.com", "10.1.2.3") != limit_key("two.com", "10.1.2.3")
    assert limit_key("one.com", "10.2.2.3") != limit_key("two.com", "10.2.2.3")
    assert limit_key("one.com", "10.3.2.3") == limit_key("two.com", "10.3.2.3")


@pytest.mark.parametrize("content", [None, b"", b"<html>Sorry</html>"])
def test_unreadable_cloudflare_ranges_stop_us(
    content: bytes | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_response(monkeypatch, content)
    with pytest.raises((RuntimeError, ValueError)):
        asyncio.run(load_cloudflare_nets())


@pytest.mark.parametrize(
    "content, charset, text",
    [
        ("João".encode(), None, "João"),
        ("João".encode("utf-8-sig"), None, "João"),
        # The header is wrong.
        ("João".encode(), "iso-8859-1", "João"),
        ("João".encode("cp1252"), "utf-8", "João"),
        ("João".encode("cp1252"), "nonsense", "João"),
        # The header is right.
        ("Привет".encode("cp1251"), "windows-1251", "Привет"),
        ("日本語".encode("shift_jis"), "SJIS", "日本語"),
        # No header, so we have to guess.
        ("João “x”".encode("cp1252"), None, "João “x”"),
        # Nothing works, but we get what we can.
        (b"\xef\xbb\xbf<html>\x81\xe9", None, "<html>\ufffdé"),
    ],
)
def test_text_encodings(content: bytes, charset: str | None, text: str) -> None:
    http_resp: Any = SimpleNamespace(charset=charset)
    assert Resp(http_resp, content).text() == text


@pytest.mark.parametrize("status", [200, 500])
def test_http_stats(
    status: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stats = myhttp.HttpStats()
    monkeypatch.setattr(myhttp, "http_stats", stats)
    monkeypatch.setattr(myhttp, "limiter", RateLimiter(one_per=0))
    monkeypatch.chdir(tmp_path)
    Path("data").mkdir()
    during: list[int] = []

    async def handle(request: web.Request) -> web.Response:
        during.append(stats.in_flight)
        return web.Response(status=status)

    async def fetch() -> None:
        app = web.Application()
        app.router.add_get("/", handle)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            url = f"http://127.0.0.1:{runner.addresses[0][1]}/"
            for _ in range(2):
                try:
                    await Req(url).get()
                except aiohttp.ClientResponseError:
                    assert status == 500
        finally:
            await runner.cleanup()

    asyncio.run(fetch())
    assert during == [1, 1]
    assert (stats.started, stats.in_flight) == (2, 0)


@pytest.mark.parametrize("how", ["declared", "undeclared", "compressed"])
@pytest.mark.parametrize(
    "size, max_mb, ok",
    [
        (20_000, 0.02, True),
        (20_001, 0.02, False),
        (2_000_000, 0.02, False),
        (2_000_000, 0, True),
    ],
)
def test_size_limit(
    how: str,
    size: int,
    max_mb: float,
    ok: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(myhttp, "MAX_MB", max_mb)
    monkeypatch.setattr(myhttp, "limiter", RateLimiter(one_per=0))
    monkeypatch.chdir(tmp_path)
    Path("data").mkdir()
    content = b"x" * size

    async def handle(request: web.Request) -> web.StreamResponse:
        if how == "declared":
            return web.Response(body=content)
        if how == "compressed":
            squeezed = gzip.compress(content)
            assert len(squeezed) < 20_000
            return web.Response(body=squeezed, headers={"Content-Encoding": "gzip"})
        resp = web.StreamResponse()
        await resp.prepare(request)
        await resp.write(content)
        return resp

    async def fetch() -> None:
        app = web.Application()
        app.router.add_get("/", handle)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            url = f"http://127.0.0.1:{runner.addresses[0][1]}/"
            if ok:
                resp = await Req(url).get()
                assert resp is not None
                assert resp.content == content
            else:
                assert await Req(url, fail_ok=True).get() is None
                with pytest.raises(TooBig):
                    await Req(url).get()
        finally:
            await runner.cleanup()

    asyncio.run(fetch())
    assert len(list(Path("data").iterdir())) == ok
