import asyncio
import json
import re

from types import SimpleNamespace
from typing import Any

import pytest

import spider

from config import make_config
from myhttp import HttpStats, Req, Resp, TryLater
from spider import Crawler, is_llmstxt


def test_retries_go_ahead_of_new_work() -> None:
    crawler = Crawler(make_config({"max_retries": 1}))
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
        config = make_config({"fetch": {"webfinger": True, "llmstxt": True}})
        crawler = Crawler(config)
        await crawler.site_for_url(site_url)
        await crawler.run_workers(1)

    asyncio.run(run())
    expected = {site_url}
    if optional_files:
        expected |= {"/.well-known/webfinger", "/llms.txt"}
    assert set(fetched) == expected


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
        crawler = Crawler(make_config({"report_interval": 0.05}))
        await crawler.queue_work(busy)
        await crawler.queue_work(busy)
        await crawler.run_workers(1)

    asyncio.run(run())
    first = capsys.readouterr().err.splitlines()[0]
    match = re.search(r"1 to do, .* 3 in flight, ([\d.]+) req/s, \d+% cpu$", first)
    assert match
    # 5 requests in at least 0.05 seconds.
    assert 0 < float(match[1]) <= 100


# A site that uses every kind of optional fetch.
BUSY_HTML = """
    <link rel="human-json" href="/human.json">
    <link rel="blogroll" type="text/xml" href="/roll.opml">
    <link rel="meta" href="/labels.rdf">
"""
VOUCHES = {"vouches": [{"url": f"https://friend{num}.example"} for num in range(5)]}


def run_main(monkeypatch: pytest.MonkeyPatch, settings: dict[str, Any]) -> set[str]:
    """Run a whole crawl with fake pages, returning the URLs requested."""
    fetched: set[str] = set()
    pages = {
        "https://home.example": BUSY_HTML,
        "/human.json": json.dumps(VOUCHES),
    }

    async def fake_get(req: Req) -> Resp | None:
        fetched.add(req.url)
        body = pages.get(req.url)
        if body is None:
            return None
        http_resp: Any = SimpleNamespace(url=req.url, headers={})
        return Resp(http_resp, body.encode())

    async def no_nets() -> None:
        pass

    monkeypatch.setattr(Req, "get", fake_get)
    monkeypatch.setattr(spider, "load_cloudflare_nets", no_nets)
    monkeypatch.setattr(spider, "configure_http", lambda **kwargs: None)
    asyncio.run(Crawler(make_config(settings)).main())
    return fetched


START = {
    "sites": ["https://home.example"],
    "wander": ["https://wander.example"],
    "directories": ["indieblog"],
}


@pytest.mark.parametrize(
    "setting, url",
    [
        ("llmstxt", "/llms.txt"),
        ("webfinger", "/.well-known/webfinger"),
        ("human_json", "/human.json"),
        ("wander", "wander.js"),
        ("blogrolls", "https://home.example/roll.opml"),
        ("rel_meta", "/labels.rdf"),
    ],
)
def test_fetch_settings(
    setting: str, url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    on = run_main(monkeypatch, {"start": START, "fetch": {setting: True}})
    off = run_main(monkeypatch, {"start": START, "fetch": {setting: False}})
    # Some requests have the whole URL, and some have it relative to the site.
    assert any(url.endswith(got) for got in on)
    assert not any(url.endswith(got) for got in off)


def test_start_directories(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched = run_main(monkeypatch, {"start": START})
    assert "https://indieblog.page/export" in fetched
    assert "https://blogroll.org/" not in fetched


def test_max_sites(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = {
        "max_sites": 3,
        "start": {"sites": ["https://home.example"], "wander": [], "directories": []},
        "fetch": {"human_json": True, "llmstxt": True},
    }
    fetched = run_main(monkeypatch, settings)
    assert {url for url in fetched if url.startswith("https:")} == {
        "https://home.example",
        "https://friend0.example",
        "https://friend1.example",
    }
    # The sites we do have are still examined completely.
    assert "/llms.txt" in fetched


@pytest.mark.parametrize("max_retries, tries", [(0, 1), (2, 3)])
def test_max_retries(max_retries: int, tries: int) -> None:
    count = 0

    async def never_works() -> None:
        nonlocal count
        count += 1
        raise TryLater(delay=0, reason="test")

    async def run() -> None:
        crawler = Crawler(make_config({"max_retries": max_retries}))
        await crawler.queue_work(never_works)
        await crawler.run_workers(1)

    asyncio.run(run())
    assert count == tries
