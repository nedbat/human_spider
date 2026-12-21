import asyncio

from types import SimpleNamespace
from typing import Any

import pytest

from myhttp import Req, Resp, TryLater
from spider import Crawler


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
