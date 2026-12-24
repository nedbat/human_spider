"""HTTP helpers."""

import asyncio
import codecs
import contextvars
import ipaddress
import json
import logging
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
logging.getLogger("bs4").setLevel(logging.ERROR)

truststore.inject_into_ssl()


def slug_for_url(url: str) -> str:
    return re.sub(r"[^\w]", "_", url.partition("://")[-1])


def guess_ext(content_type: str) -> str | None:
    # mimetypes guesses ".xsl" for this.
    if content_type == "application/xml":
        return ".xml"
    return mimetypes.guess_extension(content_type)


def ext_for_resp(content_type: str, url: str) -> str:
    """Choose a file extension for a response."""
    ext = guess_ext(content_type)
    if ext is None and "+" in content_type:
        # A type like "application/jrd+json" is also readable as its suffix.
        suffix = content_type.rpartition("+")[-1]
        ext = guess_ext(f"application/{suffix}")
    if ext is None:
        # Only the path: the host or query could end with a domain name, and
        # ".com" isn't a file extension.
        ext = Path(urllib.parse.urlparse(url).path).suffix
        if not re.fullmatch(r"\.\w+", ext):
            ext = ".dat"
    return ext


def fix_url(url: str) -> str:
    url = url.rstrip("/")
    if ":" not in url:
        url = f"https://{url}"
    return url


def root_for_url(url: str) -> str:
    parts = urllib.parse.urlparse(fix_url(url))
    return f"{parts.scheme}://{parts.netloc}"


# The longest we'll wait between requests to the same IP
MAX_ONE_PER = 10
# How many seconds we'll wait for an answer. Set by configure_http().
TIMEOUT: float = 0
# The most megabytes we'll read of a response. Zero means no limit. Set by
# configure_http().
MAX_MB: float = 0


@dataclass(frozen=True)
class Reservation:
    """A promise that one request may access a resource at a future time.

    RateLimiter.should_wait() makes one when it denies a request. The denied
    request retries at `when`, presents the reservation, and is let through.
    No other request is given the same time, so requests to a resource are
    about `one_per` seconds apart. A retry that comes back a little late can
    start a little closer than that to the next one.
    """

    # The rate-limited thing, from limit_key().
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
    # The last time a request was let through.
    last_start: float = float("-inf")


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
        one_per: float = 0,
    ) -> Reservation | None:
        """Can we access this resource now?

        Returns None if the request can go now, or the reservation for the
        slot to wait for. Pass back a reservation from an earlier call as
        `held` to claim that slot instead of taking a new one.

        `one_per` is for resources that need more seconds between requests
        than usual. It stays in effect for all later requests.
        """
        now = self.clock()
        info = self.resources.get(resource)
        if info is None:
            info = self.resources[resource] = AccessInfo(self.one_per, now)
        info.one_per = max(info.one_per, one_per)
        if held is not None and held.resource == resource:
            # Don't make a late holder wait for spacing: every holder that
            # was a little late would be given the same new time, they would
            # all come back at once, and only one could win each round.
            slot = held.when
        else:
            # A late holder may have just started, so keep new requests
            # spaced from it. Each new request gets a time of its own.
            slot = max(now, info.next_free, info.last_start + info.one_per)
            info.next_free = slot + info.one_per
        if slot > now:
            return Reservation(resource, slot)
        info.last_start = now
        return None

    def slow_down(self, resource: str) -> None:
        info = self.resources[resource]
        info.one_per = min(MAX_ONE_PER, info.one_per * 2)


# Don't request from the same IP (or domain on Cloudflare, see limit_key) too
# often. The time between requests is set by configure_http().
limiter = RateLimiter(one_per=0)


def configure_http(one_per: float, timeout: float, max_mb: float) -> None:
    """Set the limits on requests. Call this before crawling."""
    global TIMEOUT, MAX_MB
    limiter.one_per = one_per
    TIMEOUT = timeout
    MAX_MB = max_mb


# Hostname to IP address. DNS can give a different answer each time, and a
# retried request has to find the same IP to use its reservation, so look up
# each host only once per crawl.
ip_cache: dict[str, str] = {}


async def resolve(host: str) -> str:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(
        host, None, family=socket.AF_INET, type=socket.SOCK_STREAM
    )
    return str(infos[0][4][0])


async def ip_for_host(host: str) -> str:
    ip = ip_cache.get(host)
    if ip is None:
        ip = ip_cache[host] = await resolve(host)
    return ip


# Cloudflare's address ranges, filled in by load_cloudflare_nets().
cloudflare_nets: list[ipaddress.IPv4Network] = []


async def load_cloudflare_nets() -> None:
    """Read Cloudflare's address ranges. Call this before crawling."""
    global cloudflare_nets
    resp = await Req("https://www.cloudflare.com/ips-v4").get()
    nets = [ipaddress.IPv4Network(net) for net in resp.text().split()] if resp else []
    if not nets:
        # Without these the crawl would work, but take an hour longer.
        raise RuntimeError("Couldn't read Cloudflare's address ranges")
    cloudflare_nets = nets


def limit_key(host: str, ip: str) -> str:
    """What should we rate-limit on for this host?

    Usually the IP address, since that's probably one server. But thousands of
    unrelated sites can share one Cloudflare address, so there use the domain.
    """
    addr = ipaddress.IPv4Address(ip)
    if any(addr in net for net in cloudflare_nets):
        # This lumps together all of .co.uk, for example. That only makes us
        # slower than we have to be, and there aren't many of them.
        return ".".join(host.split(".")[-2:])
    return ip


class TooBig(aiohttp.ClientError):
    """A response was larger than MAX_MB."""


async def read_body(resp: aiohttp.ClientResponse) -> bytes:
    """Read a response, or raise TooBig without reading all of it."""
    limit = MAX_MB * 1_000_000 or float("inf")
    if (resp.content_length or 0) > limit:
        raise TooBig(f"{resp.content_length} bytes")
    # The length can be missing, and it's the compressed size. Some servers send
    # crawlers a small response that expands to many gigabytes, so count the
    # bytes as they're expanded.
    body = bytearray()
    async for chunk in resp.content.iter_any():
        body += chunk
        if len(body) > limit:
            raise TooBig(f"more than {MAX_MB} MB")
    return bytes(body)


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

    def next_url(self) -> str | None:
        """The next page of results, from the Link header."""
        link = self.resp.links.get("next")
        return str(link["url"]) if link else None

    def text(self) -> str:
        # Try utf-8 first: other encodings are rarely valid utf-8 by accident,
        # but the charset in the header is often wrong.
        content = self.content.removeprefix(codecs.BOM_UTF8)
        for encoding in ["utf-8", self.resp.charset]:
            if encoding:
                try:
                    return content.decode(encoding)
                except (LookupError, ValueError):
                    pass
        return content.decode("cp1252", errors="replace")

    def content_type(self) -> str:
        return self.resp.headers.get("content-type", "").partition(";")[0].strip()

    def save(self, *, dirname: str = "") -> None:
        filename = slug_for_url(self.url)
        ext = ext_for_resp(self.content_type(), self.url)
        self.path = Path(dirname, f"{filename}{ext}")
        self.path.write_bytes(self.content)

    def unsave(self) -> None:
        assert self.path is not None
        self.path.unlink()


@dataclass
class HttpStats:
    """Counts of the requests we've made."""

    started: int = 0
    in_flight: int = 0


http_stats = HttpStats()


@dataclass
class Req:
    url: str
    base: str = ""
    fail_ok: bool = False
    ok_errors: Collection[int] = ()
    ok_content_types: Collection[str] = ()
    # Seconds between requests, if this server needs more than usual.
    one_per: float = 0

    async def get(self) -> Resp | None:
        if self.base:
            url = urllib.parse.urljoin(self.base, self.url)
        else:
            url = self.url
        url = fix_url(url)

        parts = urllib.parse.urlparse(url)
        netloc = parts.netloc
        if not parts.hostname:
            raise ValueError(f"No host in {url!r}")
        ip = await ip_for_host(parts.hostname)
        show_url = f"{url} ({ip})"
        held = current_reservation.get()
        # A reservation is good for only one request.
        current_reservation.set(None)
        reservation = limiter.should_wait(
            limit_key(parts.hostname, ip), held, self.one_per
        )
        if reservation is not None:
            delay = reservation.when - limiter.clock()
            fetch_log.info("Delay %s for %.3f", show_url, delay)
            raise TryLater(
                delay=delay,
                reason=f"limit for {netloc} ({ip})",
                reservation=reservation,
            )

        fetch_log.info("Start %s", show_url)
        http_stats.started += 1
        http_stats.in_flight += 1
        try:
            async with aiohttp.ClientSession() as session:
                headers = {
                    "User-Agent": "nedbat's human website crawler, https://github.com/nedbat/human_spider",
                }
                timeout = TIMEOUT + (random.random() * 4) - 1
                async with session.get(url, timeout=timeout, headers=headers) as resp:
                    # from report import print_both
                    # print_both(f"   Got {url} ({ip}): status={resp.status}")
                    went_to = f" -> {resp.url}" if resp.history else ""
                    fetch_log.info(
                        "Fetch %s%s, status=%s", show_url, went_to, resp.status
                    )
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
                    try:
                        content = await read_body(resp)
                    except TooBig as e:
                        fetch_log.info("Too big %s: %s", show_url, e)
                        if self.fail_ok:
                            return None
                        raise
                    rresp = Resp(resp, content)
                    rresp.save(dirname="data")
                    return rresp
        except Exception as e:
            fetch_log.info("Error %s: %s: %s", show_url, e.__class__.__name__, e)
            raise
        finally:
            http_stats.in_flight -= 1
