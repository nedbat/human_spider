import asyncio
import json
import urllib.parse

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

import github_sites

from config import make_config
from spider import Crawler

TOKEN = "sekrit"


def found(repo: str, path: str = "human.json", private: bool = False) -> dict:
    """Make a search result."""
    return {
        "name": path.rpartition("/")[-1],
        "html_url": f"https://github.com/{repo}/blob/abc123/{path}",
        "repository": {"full_name": repo, "private": private},
    }


class FakeGitHub:
    """Stands in for github_sites.fetch."""

    def __init__(self) -> None:
        self.items: list[dict] = []
        self.incomplete = False
        # Repo names to About links, or error statuses.
        self.abouts: dict[str, Any] = {}
        # Raw file paths to contents.
        self.files: dict[str, str] = {}

    async def fetch(self, session: Any, url: str, token: str | None = None) -> bytes:
        parts = urllib.parse.urlparse(url)
        if parts.hostname == "raw.githubusercontent.com":
            assert token is None
            return self.files[parts.path].encode()
        assert parts.hostname == "api.github.com"
        assert token == TOKEN
        if parts.path == "/search/code":
            query = urllib.parse.parse_qs(parts.query)
            size, page = int(query["per_page"][0]), int(query["page"][0])
            data: dict[str, Any] = {
                "total_count": len(self.items),
                "incomplete_results": self.incomplete,
                "items": self.items[(page - 1) * size : page * size],
            }
        else:
            about = self.abouts.get(parts.path.removeprefix("/repos/"))
            if isinstance(about, int):
                info: Any = SimpleNamespace(real_url=url)
                raise aiohttp.ClientResponseError(info, (), status=about)
            data = {"homepage": about}
        return json.dumps(data).encode()


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setattr(github_sites, "fetch", fake.fetch)
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    monkeypatch.chdir(tmp_path)
    return fake


def run_main() -> list[str]:
    github_sites.main()
    return Path("github_sites.txt").read_text().splitlines()


def test_sites_come_from_three_places(github: FakeGitHub) -> None:
    github.items = [
        found("me/site", "static/human.json"),
        found("you/You.github.io"),
    ]
    github.abouts = {"me/site": "about.example/page"}
    github.files = {
        "/me/site/abc123/static/human.json": '{"url": "https://File.example/"}',
        "/you/You.github.io/abc123/human.json": '{"url": "https://file.example"}',
    }
    assert run_main() == [
        "https://about.example",
        "https://file.example",
        "https://you.github.io",
    ]


def test_which_files_are_used(github: FakeGitHub) -> None:
    github.items = [
        found("a/template", "src/human.json.njk"),
        found("b/private", private=True),
        found("c/other", "abi/proofOfhuman.json"),
        found("d/other", "human.jsonnet"),
    ]
    github.abouts = {
        item["repository"]["full_name"]: f"https://site{num}.example"
        for num, item in enumerate(github.items)
    }
    assert run_main() == ["https://site0.example"]


@pytest.mark.parametrize(
    "text",
    [
        "---\nlayout: none\n---\n{}",
        "[]",
        "{}",
        '{"url": 17}',
        '{"url": "{{ site.url }}"}',
        '{"url": "https://[bad"}',
        '{"url": "mailto:me@home.example"}',
        '{"url": "http://localhost:8000"}',
    ],
)
def test_unusable_files(text: str, github: FakeGitHub) -> None:
    github.items = [found("me/site")]
    github.abouts = {"me/site": "https://about.example"}
    github.files = {"/me/site/abc123/human.json": text}
    assert run_main() == ["https://about.example"]


def test_all_pages_are_read(github: FakeGitHub) -> None:
    repos = [f"me/site{num:03d}" for num in range(250)]
    github.items = [found(repo, "human.json.ts") for repo in repos]
    github.abouts = {repo: f"https://{repo[3:]}.example" for repo in repos}
    assert len(run_main()) == 250


def test_missing_repo_is_skipped(github: FakeGitHub) -> None:
    github.items = [found("a/gone", "human.json.ts"), found("b/ok", "human.json.ts")]
    github.abouts = {"a/gone": 404, "b/ok": "https://ok.example"}
    assert run_main() == ["https://ok.example"]


@pytest.mark.parametrize("problem", ["incomplete", "nothing", "limited", "no token"])
def test_failure_keeps_the_old_list(
    problem: str, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    Path("github_sites.txt").write_text("https://old.example\n")
    github.items = [found("a/ok", "human.json.ts"), found("b/bad", "human.json.ts")]
    github.abouts = {"a/ok": "https://ok.example"}
    if problem == "incomplete":
        github.incomplete = True
    elif problem == "nothing":
        github.items = []
    elif problem == "limited":
        github.abouts["b/bad"] = 403
    else:
        monkeypatch.delenv("GITHUB_TOKEN")
    with pytest.raises(SystemExit) as err:
        github_sites.main()
    # A string exits with status 1 and is shown on stderr.
    assert isinstance(err.value.code, str)
    assert Path("github_sites.txt").read_text() == "https://old.example\n"


def load_sites() -> list[str]:
    async def run() -> list[str]:
        crawler = Crawler(make_config({}))
        await crawler.load_github_sites()
        return [site.url for site in crawler.sites]

    return asyncio.run(run())


def test_crawl_reads_the_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("github_sites.txt").write_text("https://a.example\nhttps://b.example\n")
    assert load_sites() == ["https://a.example", "https://b.example"]


def test_crawl_without_the_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert load_sites() == []
    assert "make github" in capsys.readouterr().err
