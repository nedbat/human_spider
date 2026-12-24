import asyncio
import heapq
import json

from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

import mastodon

from config import make_config
from mastodon import parse_mastodon
from myhttp import RateLimiter, Req, Resp, TryLater, current_reservation
from spider import Crawler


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
SETTINGS = {
    "enabled": True,
    "followers": True,
    "following": True,
    "max_accounts": 0,
    "max_pages": 0,
}
HOME_HTML = '<a rel="me" href="https://social.example/@me">me</a>'


def profile(note: str = "", field: str = "") -> dict:
    return {"note": note, "fields": [{"name": "web", "value": field}]}


def link(url: str, attrs: str = "") -> str:
    return f'<a href="{url}" {attrs}>link</a>'


def crawl(
    monkeypatch: pytest.MonkeyPatch,
    pages: dict[str, Any],
    nexts: dict[str, str] | None = None,
    settings: dict[str, Any] | None = None,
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
    monkeypatch.setattr(mastodon, "limiter", RateLimiter(one_per=0))
    monkeypatch.setattr(mastodon, "MASTODON_PAGED_ONE_PER", 0)

    async def run() -> None:
        config = make_config({"mastodon": SETTINGS | (settings or {})})
        crawler = Crawler(config)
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


@pytest.mark.parametrize(
    "finger, looked_up",
    [
        ({"subject": "acct:me@social.example", "links": []}, True),
        ({"aliases": ["https://social.example/@me"]}, True),
        (
            {
                "links": [
                    {
                        "rel": "http://webfinger.net/rel/profile-page",
                        "href": "https://social.example/@me",
                    }
                ]
            },
            True,
        ),
        ({"links": [{"rel": "self", "href": "https://social.example/users/me"}]}, True),
        ({"links": [{"rel": "other", "href": "https://social.example/@me"}]}, False),
        ({"subject": 17, "aliases": None, "links": ["x", {"rel": "self"}]}, False),
        (["https://social.example/@me"], False),
        ("<html>not found</html>", False),
    ],
)
def test_webfinger_leads_to_accounts(
    finger: Any, looked_up: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetched = crawl(
        monkeypatch,
        {HOME: "<html></html>", "/.well-known/webfinger": finger, ME_LOOKUP: ME},
    )
    assert fetched.count(ME_LOOKUP) == looked_up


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


@pytest.mark.parametrize("max_pages, num_read", [(3, 3), (0, 21)])
def test_mastodon_reads_only_the_first_pages(
    max_pages: int, num_read: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    urls = [ME_FOLLOWERS, *(f"{ME_FOLLOWERS}&max_id={i}" for i in range(20))]
    pages: dict[str, Any] = {url: [] for url in urls}
    pages |= {HOME: HOME_HTML, ME_LOOKUP: ME, ME_FOLLOWING: []}
    fetched = crawl(
        monkeypatch,
        pages,
        nexts=dict(zip(urls, urls[1:])),
        settings={"max_pages": max_pages},
    )
    assert [url for url in fetched if url in urls] == urls[:num_read]


def test_mastodon_account_limit(monkeypatch: pytest.MonkeyPatch) -> None:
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
    fetched = crawl(monkeypatch, pages, settings={"max_accounts": 2})
    followers = [url for url in fetched if "/followers" in url]
    assert followers == [f"{API}/{num}/followers?limit=80" for num in (1, 2)]


@pytest.mark.parametrize(
    "settings, expected",
    [
        ({}, {ME_LOOKUP, ME_FOLLOWERS, ME_FOLLOWING}),
        ({"followers": False}, {ME_LOOKUP, ME_FOLLOWING}),
        ({"following": False}, {ME_LOOKUP, ME_FOLLOWERS}),
        ({"enabled": False}, set()),
    ],
)
def test_mastodon_settings(
    settings: dict[str, Any], expected: set[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    pages = {HOME: HOME_HTML, ME_LOOKUP: ME, ME_FOLLOWERS: [], ME_FOLLOWING: []}
    fetched = crawl(monkeypatch, pages, settings=settings)
    assert {url for url in fetched if url.startswith(API)} == expected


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
    monkeypatch.setattr(mastodon, "limiter", limiter)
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
        crawler = Crawler(make_config({}))
        todo: list[tuple[float, int, int, Any]] = [
            (0.0, seq, page, None) for seq, page in enumerate([2, 2, 2, 1, 1, 1, 1])
        ]
        while todo:
            now, seq, page, held = heapq.heappop(todo)
            url = ME_FOLLOWERS + ("&max_id=9" if page > 1 else "")
            token = current_reservation.set(held)
            try:
                await crawler.mastodon.read_mastodon_list(url=url, page=page)
            except TryLater as tle:
                heapq.heappush(todo, (now + tle.delay, seq, page, tle.reservation))
            finally:
                current_reservation.reset(token)

    asyncio.run(run())
    assert times[1] == [1.1, 2.2, 3.3, 4.4]
    # The second one's turn was at 3.3, but the server was busy until 5.5.
    assert times[2] == [0.0, 5.5, 6.6]
