"""HTTP helpers."""

import contextvars
import json
import mimetypes
import random
import re
import socket
import time
import urllib.parse
import warnings

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Collection

import aiohttp
import bs4
import truststore

from logs import fetch_log


warnings.filterwarnings("ignore", category=bs4.XMLParsedAsHTMLWarning)
truststore.inject_into_ssl()


def slug_for_url(url: str) -> str:
    return re.sub(r"[^\w]", "_", url.partition("://")[-1])


def fix_url(url: str) -> str:
    url = url.rstrip("/")
    if ":" not in url:
        url = f"https://{url}"
    return url


def root_for_url(url: str) -> str:
    parts = urllib.parse.urlparse(fix_url(url))
    return f"{parts.scheme}://{parts.netloc}"


# Don't request from the same IP more than once per this many seconds.
ONE_PER = .5
# The longest we'll wait between requests to the same IP
MAX_ONE_PER = 10
# How long we'll wait for an answer.
TIMEOUT = 30


@dataclass(frozen=True)
class Reservation:
    """A promise that one request may access a resource at a future time.

    RateLimiter.should_wait() makes one when it denies a request. The denied
    request retries at `when`, presents the reservation, and is let through.
    No other request is given the same time, so requests to a resource stay
    `one_per` seconds apart.
    """

    # The rate-limited thing, an IP address.
    resource: str
    # The time the request may go, on RateLimiter.clock (time.monotonic by
    # default, so not a wall-clock time).
    when: float


# The reservation held by the work item now running, if any. The work
# item's request uses it on retry so that it gets the slot it was promised.
current_reservation: contextvars.ContextVar[Reservation | None] = (
    contextvars.ContextVar("current_reservation", default=None)
)


class TryLater(Exception):
    """Raise this to try a work item again later."""

    def __init__(
        self,
        delay: float,
        reason: str,
        reservation: Reservation | None = None,
    ) -> None:
        self.delay = delay
        self.reason = reason
        self.reservation = reservation


@dataclass
class AccessInfo:
    """Information about when we can access a resource."""

    # How many seconds between requests?
    one_per: float
    # The earliest time not yet given to a request.
    next_free: float


class RateLimiter:
    """Track access to resources."""

    def __init__(
        self,
        one_per: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.one_per = one_per
        self.clock = clock
        self.resources: dict[str, AccessInfo] = {}

    def should_wait(
        self,
        resource: str,
        held: Reservation | None = None,
    ) -> Reservation | None:
        """Can we access this resource now?

        Returns None if the request can go now, or the reservation for the
        slot to wait for. Pass back a reservation from an earlier call as
        `held` to claim that slot instead of taking a new one.
        """
        now = self.clock()
        if held is not None and held.resource == resource:
            # Each request gets exactly one slot, so once a held slot has
            # arrived, no one else can be using it.
            return held if held.when > now else None
        info = self.resources.get(resource)
        if info is None:
            info = self.resources[resource] = AccessInfo(self.one_per, now)
        slot = max(now, info.next_free)
        info.next_free = slot + info.one_per
        if slot <= now:
            return None
        return Reservation(resource, slot)

    def slow_down(self, resource: str) -> None:
        info = self.resources[resource]
        info.one_per = min(MAX_ONE_PER, info.one_per * 2)


limiter = RateLimiter(one_per=ONE_PER)


@dataclass
class Resp:
    resp: aiohttp.ClientResponse
    content: bytes
    path: Path | None = None
    _soup: Any = None

    def soup(self):
        if self._soup is None:
            self._soup = bs4.BeautifulSoup(self.content, "html.parser")
        return self._soup

    @property
    def url(self) -> str:
        return str(self.resp.url)

    def json(self) -> dict:
        return json.loads(self.content)

    def text(self) -> str:
        # Assume utf-8, fix it later if we need to
        return self.content.decode("utf-8-sig")

    def content_type(self) -> str:
        return self.resp.headers.get("content-type", "").partition(";")[0].strip()

    def save(self, *, dirname: str = "") -> None:
        filename = slug_for_url(self.url)
        ext = mimetypes.guess_extension(self.content_type())
        if ext is None:
            if m := re.search(r"\.\w+$", self.url):
                ext = m.group(0)
        if ext is None:
            ext = ".dat"
        self.path = Path(dirname, f"{filename}{ext}")
        self.path.write_bytes(self.content)

    def unsave(self) -> None:
        assert self.path is not None
        self.path.unlink()


@dataclass
class Req:
    url: str
    base: str = ""
    fail_ok: bool = False
    ok_errors: Collection[int] = ()
    ok_content_types: Collection[str] = ()

    async def get(self) -> Resp | None:
        if self.base:
            url = urllib.parse.urljoin(self.base, self.url)
        else:
            url = self.url
        url = fix_url(url)

        netloc = urllib.parse.urlparse(url).netloc
        ip = socket.gethostbyname(netloc)
        show_url = f"{url} ({ip})"
        held = current_reservation.get()
        # A reservation is good for only one request.
        current_reservation.set(None)
        reservation = limiter.should_wait(ip, held)
        if reservation is not None:
            delay = reservation.when - limiter.clock()
            fetch_log.info("Delay %s for %.3f", show_url, delay)
            raise TryLater(
                delay=delay,
                reason=f"limit for {netloc} ({ip})",
                reservation=reservation,
            )

        fetch_log.info("Start %s", show_url)
        try:
            async with aiohttp.ClientSession() as session:
                headers = {
                    "User-Agent": "nedbat's human website crawler, https://github.com/nedbat/human_spider",
                }
                timeout = TIMEOUT + (random.random() * 4) - 1
                async with session.get(url, timeout=timeout, headers=headers) as resp:
                    # from report import print_both
                    # print_both(f"   Got {url} ({ip}): status={resp.status}")
                    fetch_log.info("Fetch %s, status=%s", show_url, resp.status)
                    if resp.status == 429:
                        # In practice, I haven't seen Retry-After headers, and
                        # slowing down didn't help, I just kept getting 429's,
                        # so give up.
                        return None
                    if resp.status != 200 and self.fail_ok:
                        return None
                    if resp.status in self.ok_errors:
                        return None
                    if (
                        self.ok_content_types
                        and resp.content_type not in self.ok_content_types
                    ):
                        return None
                    resp.raise_for_status()
                    rresp = Resp(resp, await resp.content.read())
                    rresp.save(dirname="data")
                    return rresp
        except Exception as e:
            fetch_log.info("Error %s: %s: %s", show_url, e.__class__.__name__, e)
            raise
