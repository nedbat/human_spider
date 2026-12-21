import asyncio

from myhttp import TryLater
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
