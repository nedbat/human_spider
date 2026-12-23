import asyncio
import heapq
import json
import re

from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

import spider

from myhttp import HttpStats, RateLimiter, Req, Resp, TryLater, current_reservation
from spider import MASTODON_MAX_PAGES, Crawler, is_llmstxt, parse_mastodon


def test_retries_go_ahead_of_new_work() -> None:
    crawler = Crawler()
    order: list[str] = []
    tried = False

    async def retried() -> None:
        nonlocal tried
        order.append("retried")
        if not tried:
            tried = True
            raise TryLater(delay=0, reason="test")

    async def new(name: str) -> None:
        order.append(name)
        # Give the retry a chance to be put back on the queue.
        await asyncio.sleep(0.01)

    async def run() -> None:
        await crawler.queue_work(retried)
        for name in ["new1", "new2", "new3"]:
            await crawler.queue_work(new, name=name)
        await crawler.run_workers(1)

    asyncio.run(run())
    assert order == ["retried", "new1", "retried", "new2", "new3"]


@pytest.mark.parametrize(
    "site_url, optional_files",
    [
        ("https://someone.neocities.org", False),
        ("https://neocities.org", True),
        ("https://notneocities.org", True),
        ("https://example.com", True),
    ],
)
def test_optional_files_skipped_on_bare_platforms(
    site_url: str, optional_files: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetched: list[str] = []

    async def fake_get(req: Req) -> Resp | None:
        fetched.append(req.url)
        if req.url != site_url:
            return None
        http_resp: Any = SimpleNamespace(url=site_url, headers={})
        return Resp(http_resp, b"<html></html>")

    monkeypatch.setattr(Req, "get", fake_get)

    async def run() -> None:
        crawler = Crawler()
        await crawler.site_for_url(site_url)
        await crawler.run_workers(1)

    asyncio.run(run())
    expected = {site_url}
    if optional_files:
        expected |= {"/.well-known/webfinger", "/llms.txt"}
    assert set(fetched) == expected


@pytest.mark.parametrize(
    "text, acct",
    [
        ("@Me@Social.example", ("me", "social.example")),
        ("me@social.example", ("me", "social.example")),
        ("https://social.example/@me", ("me", "social.example")),
        ("https://social.example/users/me/", ("me", "social.example")),
        ("https://social.example/@me/12345", None),
        ("https://www.youtube.com/@me", None),
        ("https://github.com/me", None),
        ("mailto:me@social.example", None),
        ("https://[bad/@me", None),
        ("@@", None),
        ("", None),
    ],
)
def test_parse_mastodon(text: str, acct: tuple[str, str] | None) -> None:
    assert parse_mastodon(text) == acct


API = "https://social.example/api/v1/accounts"
ME_LOOKUP = f"{API}/lookup?acct=me"
ME_FOLLOWERS = f"{API}/1/followers?limit=80"
ME_FOLLOWING = f"{API}/1/following?limit=80"
ME = {"id": "1", "url": "https://social.example/@me"}
HOME = "https://home.example"
HOME_HTML = '<a rel="me" href="https://social.example/@me">me</a>'


def profile(note: str = "", field: str = "") -> dict:
    return {"note": note, "fields": [{"name": "web", "value": field}]}


def link(url: str, attrs: str = "") -> str:
    return f'<a href="{url}" {attrs}>link</a>'


def crawl(
    monkeypatch: pytest.MonkeyPatch,
    pages: dict[str, Any],
    nexts: dict[str, str] | None = None,
) -> list[str]:
    """Crawl fake pages starting from HOME, returning the URLs requested.

    `pages` maps URLs to HTML strings, JSON data, or an int error status. `nexts` maps a URL to the
    next page of results.
    """
    fetched: list[str] = []

    async def fake_get(req: Req) -> Resp | None:
        fetched.append(req.url)
        body = pages.get(req.url)
        if body is None:
            return None
        if isinstance(body, int):
            info: Any = SimpleNamespace(real_url=req.url)
            raise aiohttp.ClientResponseError(info, (), status=body)
        next_url = (nexts or {}).get(req.url)
        links = {"next": {"url": next_url}} if next_url else {}
        http_resp: Any = SimpleNamespace(url=req.url, headers={}, links=links)
        text = body if isinstance(body, str) else json.dumps(body)
        return Resp(http_resp, text.encode())

    monkeypatch.setattr(Req, "get", fake_get)
    monkeypatch.setattr(spider, "limiter", RateLimiter(one_per=0))
    monkeypatch.setattr(spider, "MASTODON_PAGED_ONE_PER", 0)

    async def run() -> None:
        crawler = Crawler()
        await crawler.site_for_url(HOME)
        await crawler.run_workers(1)

    asyncio.run(run())
    return fetched


@pytest.mark.parametrize(
    "html",
    [
        HOME_HTML,
        '<link rel="me" href="https://social.example/@me">',
        '<meta name="fediverse:creator" content="@me@social.example">',
        HOME_HTML + '<meta name="fediverse:creator" content="@me@social.example">',
    ],
)
def test_mastodon_websites_are_crawled(
    html: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetched = crawl(
        monkeypatch,
        {
            HOME: html,
            ME_LOOKUP: ME,
            ME_FOLLOWERS: [profile(note=link("https://bio.example/about"))],
            ME_FOLLOWING: [profile(field=link("https://field.example"))],
        },
    )
    assert "https://bio.example" in fetched
    assert "https://field.example" in fetched
    assert fetched.count(ME_LOOKUP) == 1


def test_mastodon_accounts_dont_lead_to_accounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note = (
        link("https://other.example/@friend", 'class="u-url mention"')
        + link("https://other.example/tags/python", 'class="mention hashtag" rel="tag"')
        + link("https://other.example/@alt")
        + link("https://other.example/users/alt")
    )
    fetched = crawl(
        monkeypatch,
        {
            HOME: HOME_HTML,
            ME_LOOKUP: ME,
            ME_FOLLOWERS: [profile(note=note)],
            ME_FOLLOWING: [],
        },
    )
    assert ME_FOLLOWERS in fetched
    assert not [url for url in fetched if "other.example" in url]


def test_mastodon_continues_through_web_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched = crawl(
        monkeypatch,
        {
            HOME: HOME_HTML,
            ME_LOOKUP: ME,
            ME_FOLLOWERS: [profile(note=link("https://friend.example"))],
            ME_FOLLOWING: [],
            "https://friend.example": link("https://other.example/@friend", 'rel="me"'),
        },
    )
    assert "https://other.example/api/v1/accounts/lookup?acct=friend" in fetched


def test_mastodon_reads_only_the_first_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    urls = [ME_FOLLOWERS, *(f"{ME_FOLLOWERS}&max_id={i}" for i in range(20))]
    pages: dict[str, Any] = {url: [] for url in urls}
    pages |= {HOME: HOME_HTML, ME_LOOKUP: ME, ME_FOLLOWING: []}
    fetched = crawl(monkeypatch, pages, nexts=dict(zip(urls, urls[1:])))
    assert [url for url in fetched if url in urls] == urls[:MASTODON_MAX_PAGES]


def test_mastodon_account_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spider, "MASTODON_MAX_ACCOUNTS", 2)
    pages: dict[str, Any] = {HOME: ""}
    # The first account is hidden, so it doesn't count toward the limit.
    for num in range(5):
        pages[HOME] += link(f"https://social.example/@me{num}", 'rel="me"')
        pages[f"{API}/lookup?acct=me{num}"] = {
            "id": str(num),
            "url": f"https://social.example/@me{num}",
            "hide_collections": num == 0,
        }
        pages[f"{API}/{num}/followers?limit=80"] = []
        pages[f"{API}/{num}/following?limit=80"] = []
    fetched = crawl(monkeypatch, pages)
    followers = [url for url in fetched if "/followers" in url]
    assert followers == [f"{API}/{num}/followers?limit=80" for num in (1, 2)]


def test_mastodon_hidden_lists_arent_requested(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched = crawl(
        monkeypatch,
        {HOME: HOME_HTML, ME_LOOKUP: ME | {"hide_collections": True}},
    )
    assert ME_LOOKUP in fetched
    assert ME_FOLLOWERS not in fetched
    assert ME_FOLLOWING not in fetched


@pytest.mark.parametrize(
    "status, loud",
    [(None, True), (400, False), (401, False), (403, False), (404, True)],
)
def test_mastodon_unreadable_list_is_reported(
    status: int | None,
    loud: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    crawl(
        monkeypatch,
        {HOME: HOME_HTML, ME_LOOKUP: ME, ME_FOLLOWERS: status, ME_FOLLOWING: []},
    )
    out, err = capsys.readouterr()
    message = f"couldn't read page 1 of mastodon list {ME_FOLLOWERS}"
    assert message in out
    assert (message in err) == loud


def test_mastodon_rate_limited_message(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    crawl(monkeypatch, {HOME: HOME_HTML, ME_LOOKUP: ME, ME_FOLLOWING: []})
    _, err = capsys.readouterr()
    assert f"mastodon list {ME_FOLLOWERS}: rate limited (429)" in err


def test_mastodon_later_pages_are_spaced_out(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 0.0
    limiter = RateLimiter(one_per=0, clock=lambda: now)
    monkeypatch.setattr(spider, "limiter", limiter)
    times: dict[int, list[float]] = {1: [], 2: []}

    async def fake_get(req: Req) -> Resp | None:
        # Wait for the server's usual limit, as the real get() does.
        wait = limiter.should_wait("server", current_reservation.get(), req.one_per)
        if wait is not None:
            raise TryLater(delay=wait.when - now, reason="test", reservation=wait)
        times[2 if "max_id" in req.url else 1].append(round(now, 3))
        return None

    monkeypatch.setattr(Req, "get", fake_get)

    async def run() -> None:
        nonlocal now
        crawler = Crawler()
        todo: list[tuple[float, int, int, Any]] = [
            (0.0, seq, page, None) for seq, page in enumerate([2, 2, 2, 1, 1, 1, 1])
        ]
        while todo:
            now, seq, page, held = heapq.heappop(todo)
            url = ME_FOLLOWERS + ("&max_id=9" if page > 1 else "")
            token = current_reservation.set(held)
            try:
                await crawler.read_mastodon_list(url=url, page=page)
            except TryLater as tle:
                heapq.heappush(todo, (now + tle.delay, seq, page, tle.reservation))
            finally:
                current_reservation.reset(token)

    asyncio.run(run())
    assert times[1] == [1.1, 2.2, 3.3, 4.4]
    # The second one's turn was at 3.3, but the server was busy until 5.5.
    assert times[2] == [0.0, 5.5, 6.6]


@pytest.mark.parametrize(
    "text, ok",
    [
        ("# My site\n\n> All about me\n", True),
        ("# My site\n\nI explain the <html> tag\n", True),
        ("<!DOCTYPE html>\n<html>", False),
        ("\n  <html>", False),
        ("\ufeff<!doctype html>", False),
        ("Post not found.<!DOCTYPE HTML>\n<html>", False),
        ("User-agent: *\nDisallow:", False),
        ("GIF89a\x01\x00\x01\x00", False),
    ],
)
def test_is_llmstxt(text: str, ok: bool) -> None:
    assert is_llmstxt(text) == ok


def test_progress_report(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stats = HttpStats()
    monkeypatch.setattr(spider, "http_stats", stats)

    async def busy() -> None:
        stats.started += 5
        stats.in_flight = 3
        await asyncio.sleep(0.15)

    async def run() -> None:
        crawler = Crawler()
        crawler.report_interval = 0.05
        await crawler.queue_work(busy)
        await crawler.queue_work(busy)
        await crawler.run_workers(1)

    asyncio.run(run())
    first = capsys.readouterr().err.splitlines()[0]
    match = re.search(r"1 to do, .* 3 in flight, ([\d.]+) req/s, \d+% cpu$", first)
    assert match
    # 5 requests in at least 0.05 seconds.
    assert 0 < float(match[1]) <= 100
