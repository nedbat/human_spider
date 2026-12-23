from pathlib import Path

import pytest

from config import DIRECTORIES, Config, ConfigError, config_from_args, read_config
from spider import Crawler

DEFAULT_TOML = Path(__file__).parent.parent / "default.toml"


def write(tmp_path: Path, text: str) -> str:
    path = tmp_path / "test.toml"
    path.write_text(text)
    return str(path)


def test_default_toml_has_the_defaults() -> None:
    assert read_config(str(DEFAULT_TOML)) == Config()


def test_missing_settings_have_defaults(tmp_path: Path) -> None:
    config = read_config(
        write(tmp_path, "workers = 5\none_per = 2\n[mastodon]\nenabled = false\n")
    )
    assert config.workers == 5
    assert config.one_per == 2
    assert not config.mastodon.enabled
    assert config.mastodon.max_pages == Config().mastodon.max_pages
    assert config.fetch == Config().fetch


@pytest.mark.parametrize(
    "text, message",
    [
        ("wrokers = 5", "unknown settings: wrokers"),
        ("[fetch]\nllms = true", "unknown settings: fetch.llms"),
        ("fetch = true", "fetch should be a table"),
        ("workers = true", "workers should be a whole number, not True"),
        ("workers = 1.5", "workers should be a whole number, not 1.5"),
        ("workers = 0", "workers can't be 0"),
        ("max_sites = -1", "max_sites can't be -1"),
        ("one_per = nan", "one_per can't be nan"),
        ("timeout = '5'", "timeout should be a number, not '5'"),
        ("[fetch]\nllmstxt = 1", "fetch.llmstxt should be true or false, not 1"),
        ("[start]\nsites = 'x'", "start.sites should be a list of strings, not 'x'"),
        ("[start]\ndirectories = ['x']", "unknown directory in start.directories: 'x'"),
        ("workers =", "Invalid value"),
    ],
)
def test_bad_files(text: str, message: str, tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as err:
        read_config(write(tmp_path, text))
    assert message in str(err.value)
    assert "test.toml" in str(err.value)


@pytest.mark.parametrize("args", [[], ["a.toml", "b.toml"], ["missing.toml"]])
def test_command_line_needs_a_config_file(args: list[str]) -> None:
    with pytest.raises(SystemExit) as err:
        config_from_args(["spider.py", *args])
    # A string exits with status 1 and is shown on stderr.
    assert isinstance(err.value.code, str)


def test_directories_can_all_be_loaded() -> None:
    crawler = Crawler(Config())
    for name in DIRECTORIES:
        assert callable(getattr(crawler, f"load_{name}"))
