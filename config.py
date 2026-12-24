"""Read the configuration file that controls a crawl."""

import sys
import tomllib

from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

from myhttp import MAX_MB, ONE_PER, TIMEOUT


# Each of these has a Crawler.load_* method.
DIRECTORIES = (
    "github_sites",
    "indieblog",
    "blogroll_org",
    "a_website_is_a_room",
    "noai_webring",
    "ooh_directory",
    "personalsit_es",
    "bubbles_town",
    "melonland_surf_club",
    "hotline_webring",
    "geekring_net",
)


class ConfigError(Exception):
    """Something is wrong with a configuration file."""


# default.toml explains the settings.


@dataclass(frozen=True)
class StartConfig:
    sites: tuple[str, ...] = ("https://nedbatchelder.com",)
    wander: tuple[str, ...] = ("https://susam.net/wander",)
    directories: tuple[str, ...] = DIRECTORIES


@dataclass(frozen=True)
class FetchConfig:
    llmstxt: bool = True
    webfinger: bool = True
    human_json: bool = True
    wander: bool = True
    blogrolls: bool = True
    rel_meta: bool = True


@dataclass(frozen=True)
class MastodonConfig:
    enabled: bool = True
    followers: bool = True
    following: bool = True
    max_accounts: int = 0
    max_pages: int = 500


@dataclass(frozen=True)
class Config:
    workers: int = 120
    max_sites: int = 0
    one_per: float = ONE_PER
    timeout: float = TIMEOUT
    max_mb: float = MAX_MB
    max_retries: int = 20
    report_interval: float = 30
    start: StartConfig = field(default_factory=StartConfig)
    fetch: FetchConfig = field(default_factory=FetchConfig)
    mastodon: MastodonConfig = field(default_factory=MastodonConfig)


def convert(value: Any, want: Any, name: str) -> Any:
    """Check that a value from the file has the type we want."""
    if is_dataclass(want):
        if not isinstance(value, dict):
            raise ConfigError(f"{name} should be a table")
        return build(want, value, f"{name}.")
    if want is bool:
        if not isinstance(value, bool):
            raise ConfigError(f"{name} should be true or false, not {value!r}")
        return value
    if want in (int, float):
        ok_types = (int,) if want is int else (int, float)
        # bool is a subclass of int.
        if isinstance(value, bool) or not isinstance(value, ok_types):
            kind = "a whole number" if want is int else "a number"
            raise ConfigError(f"{name} should be {kind}, not {value!r}")
        # Written this way so that nan is refused too.
        if not 0 <= value < float("inf"):
            raise ConfigError(f"{name} can't be {value!r}")
        return value
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{name} should be a list of strings, not {value!r}")
    return tuple(value)


def build(cls: Any, data: dict[str, Any], prefix: str = "") -> Any:
    """Make a config dataclass from a table in the file."""
    types = {fld.name: fld.type for fld in fields(cls)}
    if unknown := [f"{prefix}{name}" for name in data if name not in types]:
        raise ConfigError(f"unknown settings: {', '.join(unknown)}")
    return cls(
        **{name: convert(val, types[name], prefix + name) for name, val in data.items()}
    )


def read_config(path: str) -> Config:
    """Read a config file. Settings it doesn't mention have their defaults."""
    try:
        config = build(Config, tomllib.loads(Path(path).read_text(encoding="utf-8")))
        for name in ["workers", "timeout", "report_interval"]:
            if not getattr(config, name):
                raise ConfigError(f"{name} can't be 0")
        for name in config.start.directories:
            if name not in DIRECTORIES:
                raise ConfigError(f"unknown directory in start.directories: {name!r}")
    except (OSError, ValueError, ConfigError) as e:
        raise ConfigError(f"Couldn't read config file {path}: {e}") from e
    return config


def config_from_args(args: list[str]) -> Config:
    """Read the config file named on the command line, or exit with a message."""
    if len(args) != 2:
        sys.exit(f"Usage: {args[0]} CONFIG.toml")
    try:
        return read_config(args[1])
    except ConfigError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    # `make spider` uses this to check the file before it deletes old results.
    config_from_args(sys.argv)
