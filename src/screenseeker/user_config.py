"""
User configuration management.

Reads and writes the config file at settings.CONFIG_PATH, which defaults to
~/.config/screenseeker/config.toml and is overridable with
SCREENSEEKER_CONFIG_PATH.
"""

import tomllib
from typing import NamedTuple

import tomli_w

from . import settings
from .exceptions import ConfigurationError

CONFIG_PATH = settings.CONFIG_PATH
CONFIG_DIR = CONFIG_PATH.parent

# Default VPN country priority (English-speaking first, then European, then other)
DEFAULT_VPN_PRIORITY = [
    "US",
    "GB",
    "CA",
    "AU",
    "NZ",
    "IE",
    "DE",
    "ES",
    "IT",
    "NL",
    "BE",
    "CH",
    "AT",
    "SE",
    "NO",
    "DK",
    "FI",
    "PT",
    "BR",
    "MX",
    "AR",
    "JP",
    "KR",
    "IN",
    "SG",
    "HK",
]


class Language(NamedTuple):
    name: str
    short: str  # For badges, where the name does not fit.


# Languages the profile offers for subtitles, by the code the subtitle API uses.
SUBTITLE_LANGUAGES = {
    "eng": Language("English", "EN"),
    "ara": Language("Arabic", "AR"),
    "zho": Language("Chinese", "ZH"),
    "nld": Language("Dutch", "NL"),
    "fra": Language("French", "FR"),
    "deu": Language("German", "DE"),
    "ita": Language("Italian", "IT"),
    "jpn": Language("Japanese", "JA"),
    "kor": Language("Korean", "KO"),
    "pol": Language("Polish", "PL"),
    "por": Language("Portuguese", "PT"),
    "spa": Language("Spanish", "ES"),
    "tur": Language("Turkish", "TR"),
}
DEFAULT_SUBTITLE_LANGUAGE = "eng"

DEFAULT_CONFIG = {
    "letterboxd": {
        "username": "",
    },
    "tmdb": {
        "api_key": "",
        "rate_limit": 5.0,
        "language": "en-US",
    },
    "profile": {
        "base_country": "FR",
        "max_vpn_suggestions": 3,
        "vpn_country_priority": DEFAULT_VPN_PRIORITY,
        "subscriptions": [],
    },
}


def config_exists() -> bool:
    return CONFIG_PATH.exists()


def load_config() -> dict:
    """Load config from disk. Raises ConfigurationError if the file doesn't exist."""
    if not CONFIG_PATH.exists():
        raise ConfigurationError(
            f"No config file found at {CONFIG_PATH}.\n"
            "Run `screenseeker config init` to get started."
        )
    with open(CONFIG_PATH, "rb") as f:
        return tomllib.load(f)


def save_config(cfg: dict) -> None:
    """Write config to disk, creating the directory if needed."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_PATH, "wb") as f:
        tomli_w.dump(cfg, f)


def get_letterboxd_username(cfg: dict) -> str:
    """Return the configured Letterboxd username."""
    return cfg.get("letterboxd", {}).get("username", "")


def get_tmdb_api_key(cfg: dict) -> str:
    """
    Return the TMDB API key.

    TMDB_API_KEY in the environment wins over the config file, so a deployment
    can supply the key as a secret instead of writing it to disk.
    """
    return settings.TMDB_API_KEY_ENV or cfg.get("tmdb", {}).get("api_key", "")


def get_subscription_profile(cfg: dict) -> dict:
    """
    Extract the subscription profile dict that WatchStrategyAnalyzer expects.
    Keys: base_country, subscriptions, vpn_country_priority, max_vpn_suggestions,
    and subtitle_language, which is empty when subtitles are not looked up.
    """
    profile = cfg.get("profile", {})
    return {
        "base_country": profile.get("base_country", "FR"),
        "subscriptions": profile.get("subscriptions", []),
        "vpn_country_priority": profile.get("vpn_country_priority", DEFAULT_VPN_PRIORITY),
        "max_vpn_suggestions": profile.get("max_vpn_suggestions", 3),
        "subtitle_language": (
            profile.get("subtitle_language", DEFAULT_SUBTITLE_LANGUAGE)
            if settings.SUBTITLE_API_KEY
            else ""
        ),
    }
