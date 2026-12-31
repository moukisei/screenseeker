"""
Subtitle languages per film, from the Streaming Availability API.

https://www.movieofthenight.com/about/api. TMDB says where a film streams but
not with which subtitles. One request covers a film in every country.

Nothing is retried here: every attempt counts against a small monthly quota,
and the next nightly run asks again anyway.
"""

from typing import Optional

import requests

from ..exceptions import SubtitleAPIError, SubtitleQuotaError
from .provider_names import provider_key

# "HBO Max on Prime Video" is, to TMDB, the provider "HBO Max Amazon Channel".
_CHANNEL_SUFFIX = {"primevideo": "Amazon Channel", "appletv": "Apple TV Channel"}

# (country, provider key) -> subtitle languages. None: the API lists none, which
# means it does not know rather than that there are none.
Subtitles = dict[tuple[str, str], Optional[set[str]]]


def _add(found: Subtitles, place: tuple[str, str], languages: set[str]) -> None:
    """A service listed twice (two qualities, say) has what either listing has."""
    found[place] = (found.get(place) or set()) | languages or None


def parse_subtitles(show: dict) -> Subtitles:
    """Read the subscription options out of the API's description of a film."""
    direct: Subtitles = {}
    bundled: Subtitles = {}

    for country, options in (show.get("streamingOptions") or {}).items():
        for option in options:
            if option["type"] not in ("subscription", "addon"):
                continue
            languages = {s["locale"]["language"] for s in option.get("subtitles") or []}
            service = provider_key(option["service"]["name"])
            addon = (option.get("addon") or {}).get("name")
            country = country.upper()

            if not addon:
                _add(direct, (country, service), languages)
            elif service in _CHANNEL_SUFFIX:
                name = f"{addon} {_CHANNEL_SUFFIX[service]}"
                _add(direct, (country, provider_key(name)), languages)
            else:
                # Paramount+ inside Canal+. Only stands for Paramount+ when its
                # own app is not listed: the two can differ.
                _add(bundled, (country, provider_key(addon)), languages)

    return {**bundled, **direct}


class SubtitleClient:
    """Asks the API about one film at a time."""

    def __init__(self, api_key: str):
        # Keys come from the provider itself or through RapidAPI.
        if api_key.startswith("motn-key-"):
            self._base_url, header = "https://api.movieofthenight.com/v4", "X-API-Key"
        else:
            self._base_url = "https://streaming-availability.p.rapidapi.com"
            header = "X-RapidAPI-Key"
        self._session = requests.Session()
        self._session.headers.update({header: api_key, "User-Agent": "ScreenSeeker/1.0"})

    def __enter__(self) -> "SubtitleClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self._session.close()

    def fetch(self, tmdb_id: int) -> Subtitles:
        """
        Subtitles for one film. Empty when the API does not know the film.

        Raises SubtitleQuotaError when asking about another film is pointless,
        SubtitleAPIError for anything else that went wrong.
        """
        try:
            response = self._session.get(f"{self._base_url}/shows/movie%2F{tmdb_id}", timeout=30)
        except requests.RequestException as exc:
            raise SubtitleAPIError(f"No answer ({type(exc).__name__})") from exc

        if response.status_code == 404:
            return {}
        if response.status_code in (401, 403):
            raise SubtitleQuotaError("The API refused the key")
        if response.status_code == 429:
            raise SubtitleQuotaError("The API's request limit is reached")
        if response.status_code != 200:
            raise SubtitleAPIError(f"The API answered {response.status_code}")

        try:
            return parse_subtitles(response.json())
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise SubtitleAPIError("The API's answer could not be read") from exc
