import asyncio
import collections
import itertools
import json
import re
import sys
import time
import urllib.parse

from collections.abc import Coroutine
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

import listparser

from config import Config, config_from_args
from mastodon import Mastodon, webfinger_accounts
from myhttp import (
    fix_url,
    root_for_url,
    slug_for_url,
    Req,
    Reservation,
    Resp,
    TryLater,
    configure_http,
    current_reservation,
    http_stats,
    load_cloudflare_nets,
)
from myjson import parse_json
from logs import fetch_log
from parse_wander import parse_wander
from report import error, print_both


# A function queued with queue_work() becomes a WorkItem. These can be retried
# if an http request raises TryLater. So it's very important that a work
# function only make one Req().get() call. If it makes more than one, the
# second could causes a retry, and the entire function will run again,
# repeating the first request.
#
# This also means everything in the function before the request must be safe to
# do over again.


# Hosting platforms where users' sites almost never have webfinger or llms.txt.
# Asking thousands of subdomains for them takes a long time and finds nothing.
BARE_PLATFORMS = [
    "bearblog.dev",
    "blogspot.com",
    "nekoweb.org",
    "neocities.org",
    "substack.com",
    "tumblr.com",
]


def on_bare_platform(url: str) -> bool:
    """Is this url a subdomain of one of the BARE_PLATFORMS?"""
    host = urllib.parse.urlparse(url).hostname or ""
    return host.endswith(tuple(f".{plat}" for plat in BARE_PLATFORMS))


def is_llmstxt(text: str) -> bool:
    """Is this really an llms.txt, not some other file the server gave us?"""
    if "\0" in text:
        # An image or other binary file.
        return False
    text = text.lstrip("\ufeff \t\r\n")
    if text.startswith(("<", "User-agent")):
        # An HTML page or a robots.txt.
        return False
    # WriteFreely's 404 page is "Post not found.<!DOCTYPE HTML>...". Only check
    # the first line, because a real llms.txt can mention HTML tags.
    first_line = text.partition("\n")[0]
    return not re.search(r"<!doctype|<html", first_line, re.IGNORECASE)


class Site:
    def __init__(self, url: str) -> None:
        self.url = url
        self.urls: set[str] = {url}
        self.vouchers: set[str] = set()
        self.author = ""
        self.human_json: str | None = None
        self.wander_js: bool = False
        self.fediverse_creator: str | None = None
        self.feeds: set[str] = set()
        self.blogroll: set[str] = set()
        self.relme: set[str] = set()
        self.webmention: set[str] = set()
        self.webfinger: bool = False
        self.llmstxt: bool = False

    def __str__(self) -> str:
        return self.url.rstrip("/")

    def __repr__(self) -> str:
        return f"Site({str(self)!r})"

    def __lt__(self, other: "Site") -> bool:
        return self.url < other.url

    def print(self) -> None:
        print(self.url)
        if len(self.urls) > 1:
            print("    urls:")
            for u in sorted(self.urls):
                print(f"        {u}")
        if self.vouchers:
            print(f"    {len(self.vouchers)} human vouchers")
            for v in self.vouchers:
                print(f"        {v}")
        if self.author:
            print(f"    Author: {self.author}")
        if self.fediverse_creator:
            print(f"    fediverse creator: {self.fediverse_creator}")
        if self.human_json:
            print(f"    human.json: {self.human_json}")
        if self.wander_js:
            print("    has wander.js")
        for feed in self.feeds:
            print(f"    feed: {feed}")
        for roll in self.blogroll:
            print(f"    blogroll: {roll}")
        for me in self.relme:
            print(f"    rel=me: {me}")
        for w in self.webmention:
            print(f"    webmention: {w}")
        if self.webfinger:
            print("    has webfinger")
        if self.llmstxt:
            print("    has llms.txt")


class Sites:
    def __init__(self) -> None:
        self.all: list[Site] = []
        self.by_url: dict[str, Site] = {}

    def for_url(self, url: str) -> tuple[Site, bool]:
        """Get a site for a URL, and whether it is new or not."""
        site = self.by_url.get(url)
        if site is None:
            site = Site(url)
            print(f"URL {url} is site {nice_id(site)}")
            self.all.append(site)
            self.by_url[url] = site
            is_new = True
        else:
            is_new = False
        return site, is_new

    def rename_site(self, site: Site, new_url: str) -> bool:
        """A site actually has a different name.

        Returns True if processing should continue on this site,
        or False if there's another site already for it.
        """
        new_site = self.by_url.get(new_url)
        if new_site is not None:
            new_site.urls.add(site.url)
            return False

        site.url = new_url
        site.urls.add(new_url)
        self.by_url[new_url] = site
        return True

    def __len__(self) -> int:
        return len(self.all)

    def __iter__(self) -> Iterator[Site]:
        return iter(self.all)


type WorkFn = Callable[..., Coroutine[Any, Any, None]]

# Lower numbers are taken from the work queue first.
RETRY_PRIORITY = 0
NEW_PRIORITY = 1


class WorkItem:
    def __init__(self, fn: WorkFn, **kwargs: Any) -> None:
        self.fn = fn
        self.kwargs = kwargs
        self.retries = 0
        self.total_delay = 0.0
        self.reservation: Reservation | None = None

    def __str__(self) -> str:
        args = ", ".join(f"{k}={v!r}" for k, v in self.kwargs.items())
        return f"{self.fn.__name__}({args})"


def nice_seconds(s: int) -> str:
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    d, h = divmod(h, 24)
    w, d = divmod(d, 7)
    parts = zip([w, d, h, m, s], "wdhms")
    return "".join(f"{n}{u}" for n, u in parts if n) or "0s"


def nice_id(obj: Any) -> str:
    import string

    alphabet = string.ascii_letters
    nid = ""
    i = id(obj)
    while i:
        i, digit = divmod(i, len(alphabet))
        nid += alphabet[digit]
    return nid


def one_from[T](them: Iterable[T]) -> T:
    """Get one item from an iterable."""
    return next(iter(them))


class Crawler:
    def __init__(self, config: Config) -> None:
        self.config = config
        # Items are (priority, sequence, work). Retries go ahead of new work
        # so they arrive close to their reserved slots, and the sequence keeps
        # each priority first-in first-out.
        self.queue: asyncio.PriorityQueue[tuple[int, int, WorkItem]] = (
            asyncio.PriorityQueue()
        )
        self.queue_seq = itertools.count()
        self.waiting: set[asyncio.Task] = set()
        self.start = 0.0
        self.chatty = False

        self.sites = Sites()
        self.people: dict[str, list[str]] = collections.defaultdict(list)
        self.human_jsons: dict[str, int] = {}
        self.wander_consoles: set[str] = set()
        self.wander_pages: set[str] = set()
        self.rels: dict[str, set[str]] = collections.defaultdict(set)
        self.webfinger_rels: dict[str, set[str]] = collections.defaultdict(set)
        self.llmstxts: set[str] = set()
        self.mastodon = Mastodon(
            config=self.config.mastodon,
            queue_work=self.queue_work,
            site_for_url=self.site_for_url,
        )

    # Generic async working

    async def worker(self) -> None:
        while True:
            _, _, work = await self.queue.get()
            retrying = False
            token = current_reservation.set(work.reservation)
            try:
                await work.fn(**work.kwargs)
                if self.chatty and work.retries > 10:
                    print_both(
                        f"** Success after {work.retries}, {work.total_delay:.3f}s: {work}"
                    )
            except TryLater as tle:
                if work.retries >= self.config.max_retries:
                    error(f"retried {work} {work.retries} times, last {tle.delay:.3f}s")
                    fetch_log.info("Quit  %s", work)
                else:
                    delay = tle.delay
                    work.retries += 1
                    work.total_delay += delay
                    work.reservation = tle.reservation
                    if self.chatty and work.retries > 10:
                        print_both(
                            f"** Retrying {work}: {work.retries}, {delay:.3f}s: {tle.reason}"
                        )
                    self.do_later(work, delay)
                    retrying = True
                    continue
            except Exception as e:
                error(f"in {work}", e)
                # if 1:#"some erroring url" in url:
                #     import traceback
                #     print(traceback.format_exc(), file=sys.stderr)
            finally:
                current_reservation.reset(token)
                if not retrying:
                    self.queue.task_done()

    async def queue_work(self, fn: WorkFn, **kwargs: Any) -> None:
        await self.put_work(WorkItem(fn, **kwargs), priority=NEW_PRIORITY)

    async def put_work(self, work: WorkItem, priority: int) -> None:
        await self.queue.put((priority, next(self.queue_seq), work))

    def do_later(self, work: WorkItem, delay: float) -> None:
        task = asyncio.create_task(self.wait_then_queue(work, delay))
        self.waiting.add(task)

        def done_callback(task):
            self.waiting.discard(task)
            self.queue.task_done()

        task.add_done_callback(done_callback)

    async def wait_then_queue(self, work: WorkItem, after: float) -> None:
        await asyncio.sleep(after)
        await self.put_work(work, priority=RETRY_PRIORITY)

    async def reporter(self) -> None:
        def sample() -> tuple[float, float, int]:
            return time.monotonic(), time.process_time(), http_stats.started

        wall, cpu, started = sample()
        while True:
            # The rates are for the time since the last report.
            await asyncio.sleep(self.config.report_interval)
            last_wall, last_cpu, last_started = wall, cpu, started
            wall, cpu, started = sample()
            secs = wall - last_wall
            if self.queue.qsize() or self.waiting:
                print(
                    "### "
                    + f"{nice_seconds(int(time.time() - self.start))}: "
                    + f"{self.queue.qsize()} to do, "
                    + f"{len(self.waiting)} waiting, "
                    + f"{len(self.sites)} sites, "
                    + f"{http_stats.in_flight} in flight, "
                    + f"{(started - last_started) / secs:.1f} req/s, "
                    + f"{(cpu - last_cpu) / secs:.0%} cpu",
                    file=sys.stderr,
                )

    async def run_workers(self, n_workers: int) -> None:
        self.start = time.time()
        workers = []
        workers += [asyncio.create_task(self.reporter())]
        workers += [asyncio.create_task(self.worker()) for _ in range(n_workers)]
        while True:
            await self.queue.join()
            if not self.waiting:
                break
            await asyncio.wait(self.waiting)
        for w in workers:
            w.cancel()

    # Specifics of blog scraping.

    async def site_for_url(self, url: str) -> Site | None:
        """Get the site for a URL, or None if it's new and we have enough sites."""
        root = root_for_url(url)
        limit = self.config.max_sites
        if limit and len(self.sites) >= limit and root not in self.sites.by_url:
            return None
        site, is_new = self.sites.for_url(root)
        if is_new:
            await self.queue_work(self.get_site_data, site=site)
        return site

    def extract_facts_from_jsonld(self, site: Site, jsonld: dict | list) -> None:
        # https://json-ld.org/
        match jsonld:
            case list():
                for jld in jsonld:
                    self.extract_facts_from_jsonld(site, jld)

            case dict():
                if at_type := jsonld.get("@type"):
                    if at_type == "Person":
                        name = jsonld.get("name", "")
                        while isinstance(name, dict):
                            name = name.get("name", "")
                        if isinstance(name, str):
                            name = [name]
                        for n in name or ():
                            self.people[n].append(f"Person on {site}")
                    author = jsonld.get("author", {})
                    while isinstance(author, dict):
                        author = author.get("name", "")
                    if isinstance(author, str) and author:
                        self.people[author].append(f"{at_type} author on {site}")
                if graph := jsonld.get("@graph"):
                    for subld in graph:
                        self.extract_facts_from_jsonld(site, subld)

    def read_meta_tags(self, site: Site, resp: Resp) -> None:
        for item in resp.soup().find_all("meta", {"name": "author", "content": True}):
            if author := item["content"].strip():
                site.author = author
                self.people[author].append(f"Author of {site}")
        for item in resp.soup().find_all(
            "meta", {"name": "fediverse:creator", "content": True}
        ):
            if creator := item["content"].strip():
                site.fediverse_creator = creator

    def read_feed_links(self, site: Site, resp: Resp) -> None:
        mimetypes = [
            "application/atom+xml",
            "application/rss+xml",
        ]
        for mimetype in mimetypes:
            for item in resp.soup().find_all(
                "link", {"rel": "alternate", "type": mimetype, "href": True}
            ):
                if href := item["href"].strip():
                    if "/comments/" not in href:
                        href = urllib.parse.urljoin(site.url, href)
                        site.feeds.add(href)

    async def read_blogrolls(self, site: Site, resp: Resp) -> None:
        """Read the blogrolls from a site."""
        if not self.config.fetch.blogrolls:
            return
        for item in resp.soup().find_all(
            "link", {"rel": "blogroll", "type": "text/xml", "href": True}
        ):
            if href := item["href"].strip():
                await self.queue_work(self.read_one_blogroll, site=site, href=href)

    async def read_one_blogroll(self, site: Site, href: str) -> None:
        req = Req(href, base=site.url, fail_ok=True)
        site.blogroll.add(req.url)
        roll_resp = await req.get()
        if roll_resp:
            await self.read_opml(roll_resp)

    async def read_opml(self, resp: Resp) -> None:
        opml = listparser.parse(resp.text())
        for feed in opml.get("feeds", ()):
            url = feed.get("url")
            if url is not None:
                await self.site_for_url(url)

    def read_jsonld(self, site: Site, resp: Resp) -> None:
        for i, item in enumerate(
            resp.soup().find_all("script", {"type": "application/ld+json"})
        ):
            jsonld_str = item.string
            if not jsonld_str:
                continue
            filename = slug_for_url(site.url) + f"_ldjson_{i:03d}.json"
            Path("data", filename).write_text(jsonld_str)
            try:
                jsonld = parse_json(jsonld_str)
            except Exception as e:
                error(f"parsing jsonld from {site}", e, tb=False)
            else:
                self.extract_facts_from_jsonld(site, jsonld)

    def read_relme(self, site: Site, resp: Resp) -> None:
        # <a href="https://bsky.app/profile/nedbat.com" rel="me">bluesky</a>
        for tag in resp.soup().find_all(["a", "link"], {"rel": "me", "href": True}):
            if href := tag["href"].strip():
                site.relme.add(href)

    def read_webmention(self, site: Site, resp: Resp) -> None:
        # <link rel="webmention" href="https://webmention.io/nedbatchelder.com/webmention">
        for link in resp.soup().find_all("link", {"rel": "webmention", "href": True}):
            if href := link["href"].strip():
                site.webmention.add(href)

    async def read_rels(self, site: Site, resp: Resp) -> None:
        for tag in resp.soup().find_all(["link", "a"], {"rel": True}):
            for rel in tag["rel"]:
                self.rels[rel].add(site.url)
                if rel == "meta":
                    print_both(f"rel=meta on {site}: {tag}")
                    if self.config.fetch.rel_meta:
                        await self.queue_work(
                            self.just_fetch, site=site, url=tag["href"]
                        )

    async def read_wanderjs(self, console_url: str) -> None:
        # https://codeberg.org/susam/wander#readme
        site = await self.site_for_url(console_url)
        if site is None or site.wander_js:
            return
        resp = await Req(
            "wander.js",
            base=console_url.rstrip("/") + "/",
            fail_ok=True,
            ok_content_types=["text/javascript", "application/javascript"],
        ).get()
        if resp is not None:
            site.wander_js = True
            try:
                wander_data = parse_wander(resp.text())
            except Exception as e:
                error(f"parsing wander.js from {console_url}", e, tb=False)
                return
            for console in wander_data["consoles"]:
                console = fix_url(console)
                self.wander_consoles.add(console)
                await self.queue_work(self.read_wanderjs, console_url=console)
            for page in wander_data["pages"]:
                page = fix_url(page)
                self.wander_pages.add(page)
                await self.site_for_url(page)

    async def read_webfinger(self, site: Site) -> None:
        # https://swicg.github.io/activitypub-webfinger/#forward-discovery
        resp = await Req("/.well-known/webfinger", base=site.url, fail_ok=True).get()
        if resp:
            site.webfinger = True
            try:
                finger = resp.json()
                await self.mastodon.queue_accounts(webfinger_accounts(finger))
                for link in finger["links"]:
                    self.webfinger_rels[link["rel"]].add(site.url)
            except (ValueError, KeyError):
                pass

    async def read_llmstxt(self, site: Site) -> None:
        resp = await Req("/llms.txt", base=site.url, fail_ok=True).get()
        if resp:
            if is_llmstxt(resp.text()):
                site.llmstxt = True
                self.llmstxts.add(resp.url)
            else:
                resp.unsave()

    async def just_fetch(self, site: Site, url: str) -> None:
        """Fetch a url just so it will be saved for examination."""
        await Req(url, base=site.url, fail_ok=True).get()

    async def get_site_data(self, site: Site) -> None:
        # fail_ok=True because bots might be forbidden
        page_resp = await Req(site.url, fail_ok=True).get()
        if page_resp is None:
            return

        new_url = root_for_url(page_resp.url)
        if new_url != site.url:
            print(f"Changing {site.url} to {new_url} for site {nice_id(site)}")
            if not self.sites.rename_site(site, new_url):
                return

        self.read_meta_tags(site, page_resp)
        self.read_feed_links(site, page_resp)
        self.read_jsonld(site, page_resp)
        self.read_relme(site, page_resp)
        await self.mastodon.queue_accounts(
            [site.fediverse_creator or "", *sorted(site.relme)]
        )
        await self.read_rels(site, page_resp)
        self.read_webmention(site, page_resp)
        await self.read_blogrolls(site, page_resp)
        if not on_bare_platform(site.url):
            if self.config.fetch.webfinger:
                await self.queue_work(self.read_webfinger, site=site)
            if self.config.fetch.llmstxt:
                await self.queue_work(self.read_llmstxt, site=site)

        hjurl = ""
        if page_resp is not None:
            for item in page_resp.soup().find_all(
                "link", {"rel": "human-json", "href": True}
            ):
                hjurl = item["href"]
                break
        if hjurl and self.config.fetch.human_json:
            await self.queue_work(self.read_human_json, site=site, hjurl=hjurl)

    async def read_human_json(self, site: Site, hjurl: str) -> None:
        resp = await Req(hjurl, base=site.url).get()
        if resp is None:
            error(f"human.json: {hjurl} returned error")
            return

        if b"<html" in resp.content:
            error(f"{hjurl} served HTML")
            return

        site.human_json = hjurl
        try:
            hj = resp.json()
        except Exception as e:
            error(f"reading human.json from {resp.url}", e, tb=False)
            return

        try:
            self.human_jsons[site.url] = len(hj.get("vouches", []))
            for vouch in hj.get("vouches", []):
                vurl = fix_url(vouch["url"])
                vsite = await self.site_for_url(vurl)
                if vsite is not None:
                    vsite.vouchers.add(site.url)
        except Exception as e:
            error(f"reading human.json from {resp.url}", e)

    # One-off blog sources.

    async def load_indieblog(self) -> None:
        # https://indieblog.page/
        resp = await Req("https://indieblog.page/export").get()
        if resp is not None:
            for feed in resp.json():
                await self.site_for_url(feed["homepage"])

    async def load_blogroll_org(self) -> None:
        # https://blogroll.org/
        resp = await Req("https://blogroll.org/").get()
        if resp is not None:
            for entry in resp.soup().find_all(
                "a", {"class": "entry-main", "href": True}
            ):
                await self.site_for_url(entry["href"])

    async def load_a_website_is_a_room(self) -> None:
        # https://a-website-is-a-room.net/
        url = "https://docs.google.com/spreadsheets/d/1KjiqdG8EmGd8oPVSNwRcFedNQPG1A45ycoRpYvGzKIg/gviz/tq?gid=0&tq=select%20B%20order%20by%20D%20desc&tqx=responseHandler:gimmedata"
        resp = await Req(url).get()
        if resp is not None:
            text = resp.text()
            json_text = text[text.find("{") : text.rfind("}") + 1]
            for row in json.loads(json_text)["table"]["rows"]:
                await self.site_for_url(row["c"][0]["v"])

    async def load_noai_webring(self) -> None:
        # https://baccyflap.com/noai
        resp = await Req("https://baccyflap.com/noai/webring.json").get()
        if resp is not None:
            for site in resp.json():
                await self.site_for_url(site["url"])

    async def load_ooh_directory(self) -> None:
        # https://ooh.directory/
        for line in Path("ooh_directory.txt").open():
            await self.site_for_url(line.strip())

    async def load_github_sites(self) -> None:
        # Sites that seem to have a human.json, from github_sites.py.
        path = Path("github_sites.txt")
        if not path.exists():
            error(f"no {path}, run `make github` to create it")
            return
        for line in path.open():
            await self.site_for_url(line.strip())

    async def load_personalsit_es(self) -> None:
        # https://personalsit.es/
        resp = await Req("https://personalsit.es").get()
        if resp is not None:
            # <li id="https://etc" class="item">
            for entry in resp.soup().find_all("li", {"class": "item", "id": True}):
                await self.site_for_url(entry["id"])

    async def load_bubbles_town(self) -> None:
        resp = await Req("https://bubbles.town/blogs.opml").get()
        if resp:
            await self.read_opml(resp)

    async def load_melonland_surf_club(self, url_suffix: str = "") -> None:
        resp = await Req(f"surf-club{url_suffix}", base="https://melonland.net").get()
        if resp:
            for atag in resp.soup().css.select(".result .site-url a"):
                await self.site_for_url(atag["href"])
            if not url_suffix:
                suffixes = set(re.findall(r'<a href="surf-club(-\d+.html)">', resp.text()))
                # Each page is its own work item so a rate-limit retry only
                # refetches that page, not the first page too.
                for suffix in suffixes:
                    await self.queue_work(self.load_melonland_surf_club, url_suffix=suffix)

    async def load_hotline_webring(self) -> None:
        resp = await Req("https://hotlinewebring.club/").get()
        if resp:
            for atag in resp.soup().css.select(".redirections .url a"):
                await self.site_for_url(atag["href"])

    async def load_geekring_net(self) -> None:
        resp = await Req("https://geekring.net/list.txt").get()
        if resp:
            for line in resp.text().splitlines():
                parts = line.split("\t")
                if "//" in parts[1]:
                    await self.site_for_url(parts[1])

    # Main code

    def print_results(self) -> None:
        print(f"\n\nFound {len(self.sites)} sites ({len(self.sites.by_url)} by url):")
        for site in sorted(self.sites):
            site.print()

        human_sites = [s for s in self.sites if s.vouchers]
        print(f"\n\nFound {len(human_sites)} human sites:")
        for site in sorted(human_sites):
            site.print()

        human_feeds = [s for s in human_sites if s.feeds]
        print(f"\n\nFound {len(human_feeds)} human sites with feeds:")
        for site in sorted(human_feeds):
            site.print()

        print(f"\nFound {len(self.people)} people:")
        for name, person in sorted(self.people.items()):
            print(name)
            for fact in sorted(set(person)):
                print(f"    {fact}")

        print(f"\nFound {len(self.human_jsons)} human.json files:")
        print("\n".join(f"{n:4d}: {u}" for u, n in sorted(self.human_jsons.items())))
        print(f"{sum(self.human_jsons.values()):4d}  total")

        print(f"\nFound {len(self.wander_consoles)} wander consoles:")
        print("\n".join(sorted(self.wander_consoles)))
        print(f"\nFound {len(self.wander_pages)} wander pages:")
        print("\n".join(sorted(self.wander_pages)))

        creators = {s.fediverse_creator for s in self.sites}
        print(f"\nFound {len(creators)} fediverse creators")

        self.mastodon.print_results()

        feeds = sum(len(s.feeds) for s in self.sites)
        print(f"\nFound {feeds} feeds")

        rolls = sum(len(s.blogroll) for s in self.sites)
        print(f"\nFound {rolls} blogrolls")

        # rel= attributes have lots of single-use names that don't seem valid
        # to me, so omit them.
        rels = [(k, v) for k, v in self.rels.items() if len(v) > 1]
        print(f"\nFound {len(rels)} rel=")
        for rel, rel_urls in sorted(rels):
            print(f"{rel}: {len(rel_urls)} urls, like {one_from(rel_urls)}")

        print(f"\nFound {len(self.webfinger_rels)} webfinger rels")
        for rel, rel_urls in sorted(self.webfinger_rels.items()):
            print(f"{rel}: {len(rel_urls)} urls, like {one_from(rel_urls)}")

        print(f"\nFound {len(self.llmstxts)} llms.txt")
        print("\n".join(sorted(self.llmstxts)))

    async def main(self) -> None:
        configure_http(
            one_per=self.config.one_per,
            timeout=self.config.timeout,
            max_mb=self.config.max_mb,
        )
        await load_cloudflare_nets()

        for url in self.config.start.sites:
            await self.site_for_url(url)
        if self.config.fetch.wander:
            for url in self.config.start.wander:
                await self.queue_work(self.read_wanderjs, console_url=url)
        for name in self.config.start.directories:
            await self.queue_work(getattr(self, f"load_{name}"))

        await self.run_workers(self.config.workers)
        self.print_results()


if __name__ == "__main__":
    asyncio.run(Crawler(config_from_args(sys.argv)).main())
