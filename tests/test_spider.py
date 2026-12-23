import asyncio
import re

from types import SimpleNamespace
from typing import Any

import pytest

import spider

from myhttp import HttpStats, Req, Resp, TryLater
from spider import Crawler, is_llmstxt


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
