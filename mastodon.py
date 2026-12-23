import re
import urllib.parse

from typing import Any, Awaitable, Callable, Iterable, Iterator

import aiohttp
import bs4

from config import MastodonConfig
from myhttp import (
    Req,
    TryLater,
    current_reservation,
    limiter,
)
from report import error

# Sites with profile URLs that look like Mastodon's, but aren't.
NOT_MASTODON = [
    "medium.com",
    "substack.com",
    "threads.com",
    "threads.net",
    "tiktok.com",
    "youtube.com",
]

# The webfinger links that point to the account itself.
WEBFINGER_ACCOUNT_RELS = [
    "self",
    "http://webfinger.net/rel/profile-page",
    "https://webfinger.net/rel/profile-page",
]


# Mastodon servers usually allow 300 API requests per 5 minutes.
MASTODON_ONE_PER = 1.1
# They also allow only 300 requests per 15 minutes for pages after the first.
MASTODON_PAGED_ONE_PER = 3.3
# The most accounts a server will put on a page.
MASTODON_PAGE_SIZE = 80


def mastodon_profile_links(account: dict) -> Iterator[str]:
    """The websites linked from a Mastodon profile, as returned by the API."""
    values = [account.get("note")]
    values += [field.get("value") for field in account.get("fields") or []]
    # The div is because BeautifulSoup warns about text with no tags.
    html = f"<div>{' '.join(v for v in values if v)}</div>"
    for tag in bs4.BeautifulSoup(html, "html.parser").find_all("a", href=True):
        if {"mention", "hashtag"} & set(tag.get("class") or []):
            continue
        if "tag" in (tag.get("rel") or []):
            continue
        href = str(tag["href"]).strip()
        try:
            parts = urllib.parse.urlparse(href)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                continue
        except ValueError:
            continue
        # Fediverse profiles and posts would only lead us to their servers.
        if re.match(r"/(@|users/)[^/]", parts.path):
            continue
        yield href


def wait_for_mastodon_page(host: str) -> None:
    """Raise TryLater if it's too soon to ask this host for a page after the first."""
    resource = f"mastodon pages on {host}"
    held = current_reservation.get()
    if held is not None and held.resource != resource:
        # We've had our turn here, and then had to wait for the usual limit.
        return
    reservation = limiter.should_wait(resource, held, MASTODON_PAGED_ONE_PER)
    if reservation is not None:
        raise TryLater(
            delay=reservation.when - limiter.clock(),
            reason=f"limit for {resource}",
            reservation=reservation,
        )


def parse_mastodon(text: str) -> tuple[str, str] | None:
    """Get (user, host) from @user@host or a profile URL, or None if it's neither."""
    text = text.strip()
    if match := re.fullmatch(r"@?([\w.-]+)@([\w.-]+\.\w+)", text):
        user, host = match.groups()
    else:
        try:
            parts = urllib.parse.urlparse(text)
            host = parts.hostname or ""
        except ValueError:
            return None
        match = re.fullmatch(r"/(?:@|users/)([\w.-]+)/?", parts.path)
        if parts.scheme not in ("http", "https") or not host or not match:
            return None
        user = match[1]
    host = host.lower()
    if any(host == site or host.endswith(f".{site}") for site in NOT_MASTODON):
        return None
    return user.lower(), host


def webfinger_accounts(finger: Any) -> Iterator[str]:
    """The handles and URLs in a webfinger response that might be accounts."""
    # Anyone can put anything in this file, so don't trust its structure.
    if not isinstance(finger, dict):
        return
    texts = [finger.get("subject")]
    aliases = finger.get("aliases")
    if isinstance(aliases, list):
        texts += aliases
    links = finger.get("links")
    if isinstance(links, list):
        for link in links:
            if isinstance(link, dict) and link.get("rel") in WEBFINGER_ACCOUNT_RELS:
                texts.append(link.get("href"))
    for text in texts:
        if isinstance(text, str):
            yield text.removeprefix("acct:")


class Mastodon:
    """Crawl Mastodon accounts to find websites.

    Web pages lead to accounts, and the profiles of an account's followers and
    follows lead to more web pages. We never examine an account just because
    another account is connected to it.
    """

    def __init__(
        self,
        config: MastodonConfig,
        queue_work: Callable[..., Awaitable[None]],
        site_for_url: Callable[[str], Awaitable[Any]],
    ) -> None:
        self.config = config
        self.queue_work = queue_work
        self.site_for_url = site_for_url
        # Accounts we've queued, as (user, host).
        self.queued: set[tuple[str, str]] = set()
        # URLs of accounts that exist, and whether their lists are public.
        self.accounts: dict[str, bool] = {}
        self.pages = 0

    async def queue_accounts(self, texts: Iterable[str]) -> None:
        """Examine the accounts among these handles and URLs."""
        if not self.config.enabled:
            return
        for text in texts:
            acct = parse_mastodon(text)
            if acct is not None and acct not in self.queued:
                self.queued.add(acct)
                user, host = acct
                await self.queue_work(self.read_mastodon_account, user=user, host=host)

    def enough(self) -> bool:
        """Have we read the lists of as many accounts as we want to?"""
        # Each account can lead to hundreds of sites, which lead to more accounts,
        # so without a limit we might never finish.
        limit = self.config.max_accounts
        return bool(limit) and sum(self.accounts.values()) >= limit

    async def read_mastodon_account(self, user: str, host: str) -> None:
        if self.enough():
            return
        # Many of these aren't Mastodon accounts, so failing is fine.
        resp = await Req(
            f"https://{host}/api/v1/accounts/lookup?acct={user}",
            fail_ok=True,
            ok_content_types=["application/json"],
            one_per=MASTODON_ONE_PER,
        ).get()
        if resp is None:
            return
        account = resp.json()
        if not isinstance(account, dict) or not account.get("id"):
            return
        # One account can be mentioned with different host names.
        url = account.get("url") or f"https://{host}/@{user}"
        # Other workers may have reached the limit during our request.
        if url in self.accounts or self.enough():
            return
        public = not account.get("hide_collections")
        self.accounts[url] = public
        if public:
            kinds = {
                "followers": self.config.followers,
                "following": self.config.following,
            }
            for kind in [kind for kind, wanted in kinds.items() if wanted]:
                await self.queue_work(
                    self.read_mastodon_list,
                    url=f"https://{host}/api/v1/accounts/{account['id']}/{kind}?limit={MASTODON_PAGE_SIZE}",
                    page=1,
                )

    async def read_mastodon_list(self, url: str, page: int) -> None:
        """Read one page of an account's followers or follows."""
        if page > 1:
            wait_for_mastodon_page(urllib.parse.urlparse(url).netloc)
        failure = f"couldn't read page {page} of mastodon list {url}"
        try:
            resp = await Req(url, one_per=MASTODON_ONE_PER).get()
        except aiohttp.ClientResponseError as e:
            if e.status in (400, 401, 403):
                # Some servers don't show lists to the public. That's expected,
                # so don't clutter stderr with it. Sharkey refuses with a 400.
                print(f"** Error {failure}: list isn't public: status {e.status}")
            else:
                error(f"{failure}: status {e.status}")
            return
        if resp is None:
            error(f"{failure}: rate limited (429)")
            return
        self.pages += 1
        for account in resp.json():
            for link in mastodon_profile_links(account):
                await self.site_for_url(link)
        next_url = resp.next_url()
        limit = self.config.max_pages
        if next_url and (not limit or page < limit):
            await self.queue_work(self.read_mastodon_list, url=next_url, page=page + 1)

    def print_results(self) -> None:
        public = sum(self.accounts.values())
        print(
            f"\nFound {len(self.accounts)} mastodon accounts, "
            + f"{public} with public lists (limit {self.config.max_accounts or 'none'}), "
            + f"read {self.pages} pages"
        )
