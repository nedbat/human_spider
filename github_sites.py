"""Find sites that might have a human.json by looking for the file on GitHub.

Writes github_sites.txt for the crawl to read. These are only hints about where
to look: anyone can put any human.json in a repo, so the crawl uses only the
files it finds on the sites themselves.
"""

import asyncio
import json
import os
import re
import sys
import urllib.parse

from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import aiohttp

from myhttp import root_for_url


API = "https://api.github.com"
QUERY = "vouches filename:human.json"
SITES_FILE = "github_sites.txt"
PAGE_SIZE = 100
# GitHub won't return more than 1000 results for a search.
MAX_PAGES = 10
# GitHub asks clients not to make too many requests at once.
MAX_REQUESTS = 10


class SearchError(Exception):
    """We couldn't get a complete answer from GitHub."""


async def fetch(
    session: aiohttp.ClientSession, url: str, token: str | None = None
) -> bytes:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with session.get(url, headers=headers) as resp:
        resp.raise_for_status()
        return await resp.read()


async def search(session: aiohttp.ClientSession, token: str) -> list[dict]:
    """Get all of the search results."""
    items: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        query = urllib.parse.urlencode(
            {"q": QUERY, "per_page": PAGE_SIZE, "page": page}
        )
        data = json.loads(await fetch(session, f"{API}/search/code?{query}", token))
        if data["incomplete_results"]:
            raise SearchError("GitHub returned incomplete results")
        items += data["items"]
        if len(data["items"]) < PAGE_SIZE:
            break
    else:
        print(f"Warning: GitHub found {data['total_count']}, but only gave us {len(items)}")
    return items


def is_wanted(item: dict) -> bool:
    """Is this search result a public human.json, or a template for one?"""
    if item["repository"]["private"]:
        return False
    return re.fullmatch(r"human\.json(\..+)?", item["name"]) is not None


def site_roots(urls: Iterable[Any]) -> Iterator[str]:
    """The root addresses of the usable URLs. People can write anything."""
    for url in urls:
        if not isinstance(url, str):
            continue
        try:
            root = root_for_url(url.strip()).lower()
            parts = urllib.parse.urlparse(root)
            host = parts.hostname or ""
        except ValueError:
            continue
        if parts.scheme in ("http", "https") and re.fullmatch(r"[\w.-]+\.\w[\w-]*", host):
            yield root


async def urls_for_repo(
    session: aiohttp.ClientSession, repo: str, token: str
) -> list[Any]:
    """The site addresses that a repo's name and About panel give us."""
    urls = []
    name = repo.partition("/")[-1]
    if name.lower().endswith(".github.io"):
        urls.append(name)
    try:
        info = json.loads(await fetch(session, f"{API}/repos/{repo}", token))
    except aiohttp.ClientResponseError as e:
        # The search can be out of date about repos that are gone.
        if e.status != 404:
            raise
        print(f"Skipping the About link for {repo}: repo not found")
    else:
        urls.append(info.get("homepage"))
    return urls


async def urls_for_file(session: aiohttp.ClientSession, html_url: str) -> list[Any]:
    """The site address in a human.json file."""
    raw_url = html_url.replace(
        "https://github.com/", "https://raw.githubusercontent.com/", 1
    ).replace("/blob/", "/", 1)
    try:
        human = json.loads(await fetch(session, raw_url))
    except (aiohttp.ClientError, TimeoutError, ValueError) as e:
        # Some of these are really templates, and we have other ways to find
        # the site.
        print(f"Couldn't read {html_url}: {e.__class__.__name__}: {e}")
        return []
    return [human.get("url")] if isinstance(human, dict) else []


async def find_sites(token: str) -> set[str]:
    limit = asyncio.Semaphore(MAX_REQUESTS)

    async def limited(fn, *args) -> list[Any]:
        async with limit:
            return await fn(session, *args)

    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        items = [item for item in await search(session, token) if is_wanted(item)]
        repos = sorted({item["repository"]["full_name"] for item in items})
        files = [item["html_url"] for item in items if item["name"] == "human.json"]
        print(f"Found {len(items)} files in {len(repos)} repos")
        results = await asyncio.gather(
            *(limited(urls_for_repo, repo, token) for repo in repos),
            *(limited(urls_for_file, file) for file in files),
        )
    return {root for urls in results for root in site_roots(urls)}


def main() -> None:
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        sys.exit("Set GITHUB_TOKEN to a GitHub token. It doesn't need any scopes.")
    try:
        sites = asyncio.run(find_sites(token))
        if not sites:
            raise SearchError("No sites found")
    except (aiohttp.ClientError, TimeoutError, ValueError, SearchError) as e:
        sys.exit(f"{SITES_FILE} not changed: {e.__class__.__name__}: {e}")
    Path(SITES_FILE).write_text("".join(f"{site}\n" for site in sorted(sites)))
    print(f"Wrote {len(sites)} sites to {SITES_FILE}")


if __name__ == "__main__":
    main()
