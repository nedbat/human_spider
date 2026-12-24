"""Read the configuration file that controls a crawl."""

import sys
import tomllib

from dataclasses import dataclass, fields, is_dataclass
from pathlib import Path
from typing import Any


# This explains the settings, and is the only place that has their defaults.
DEFAULTS = Path(__file__).with_name("default.toml")

# The names start.directories can use. Each has a Crawler.load_* method.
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


@dataclass(frozen=True)
class StartConfig:
    sites: tuple[str, ...]
    wander: tuple[str, ...]
    directories: tuple[str, ...]


@dataclass(frozen=True)
class FetchConfig:
    llmstxt: bool
    webfinger: bool
    human_json: bool
    wander: bool
    blogrolls: bool
    rel_meta: bool


@dataclass(frozen=True)
class MastodonConfig:
    enabled: bool
    followers: bool
    following: bool
    max_accounts: int
    max_pages: int


@dataclass(frozen=True)
class Config:
    workers: int
    max_sites: int
    one_per: float
    timeout: float
    max_mb: float
    max_retries: int
    report_interval: float
    start: StartConfig
    fetch: FetchConfig
    mastodon: MastodonConfig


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
    if missing := [f"{prefix}{name}" for name in types if name not in data]:
        raise ConfigError(f"missing settings: {', '.join(missing)}")
    return cls(
        **{name: convert(val, types[name], prefix + name) for name, val in data.items()}
    )


def merge(base: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    """Combine two sets of settings, table by table."""
    merged = dict(base)
    for name, value in changes.items():
        old = merged.get(name)
        if isinstance(old, dict) and isinstance(value, dict):
            value = merge(old, value)
        merged[name] = value
    return merged


def read_toml(path: Path) -> dict[str, Any]:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def make_config(settings: dict[str, Any]) -> Config:
    """Make a Config from some settings, with default.toml supplying the rest."""
    config = build(Config, merge(read_toml(DEFAULTS), settings))
    for name in ["workers", "timeout", "report_interval"]:
        if not getattr(config, name):
            raise ConfigError(f"{name} can't be 0")
    for name in config.start.directories:
        if name not in DIRECTORIES:
            raise ConfigError(f"unknown directory in start.directories: {name!r}")
    return config


def read_config(path: str) -> Config:
    """Read a config file. Settings it doesn't mention have their defaults."""
    # Check the defaults alone first, so that errors name the right file.
    for file in [DEFAULTS, Path(path)]:
        try:
            config = make_config(read_toml(file))
        except (OSError, ValueError, ConfigError) as e:
            raise ConfigError(f"Couldn't read config file {file}: {e}") from e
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
