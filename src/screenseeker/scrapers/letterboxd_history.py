"""
Reading a member's watch history.

Two sources. The account export (a ZIP the member downloads) holds everything
but is manual; the public RSS feed holds only recent diary entries but needs
nobody. The watched pages themselves refuse automated requests.
"""

import csv
import io
import warnings
import zipfile
from typing import Optional

import requests
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning
from pydantic import BaseModel

from ..exceptions import ConfigurationError

# A real export is well under this; anything larger is not one.
MAX_CSV_BYTES = 10 * 1024 * 1024


class Viewing(BaseModel):
    """One film a member has seen."""

    title: str
    year: Optional[int] = None
    tmdb_id: Optional[int] = None
    rating: Optional[float] = None
    watched_on: Optional[str] = None


def _number(value, cast):
    try:
        return cast(value)
    except (TypeError, ValueError):
        return None


def fetch_feed(username: str, timeout: int = 15) -> str:
    """The raw RSS feed for an account."""
    response = requests.get(
        f"https://letterboxd.com/{username}/rss/",
        headers={"User-Agent": "ScreenSeeker/1.0"},
        timeout=timeout,
    )
    response.raise_for_status()
    return response.text


def parse_feed(text: str) -> list[Viewing]:
    """Film viewings in a feed. Lists and TV entries are skipped."""
    # html.parser lowercases tag names and needs no extra dependency.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)
        soup = BeautifulSoup(text, "html.parser")

    def field(item, name: str) -> Optional[str]:
        tag = item.find(name)
        return tag.get_text(strip=True) if tag else None

    viewings = []
    for item in soup.find_all("item"):
        title = field(item, "letterboxd:filmtitle")
        if not title or field(item, "tmdb:tvid"):
            continue
        viewings.append(
            Viewing(
                title=title,
                year=_number(field(item, "letterboxd:filmyear"), int),
                tmdb_id=_number(field(item, "tmdb:movieid"), int),
                rating=_number(field(item, "letterboxd:memberrating"), float),
                watched_on=field(item, "letterboxd:watcheddate"),
            )
        )
    return viewings


def parse_export(data: bytes) -> list[Viewing]:
    """
    Every film in a Letterboxd export ZIP, one Viewing each.

    Only the top-level files are read: the archive also has folders of deleted
    entries using the same names.
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ConfigurationError("That file is not a ZIP archive.") from None

    seen: dict[tuple[str, Optional[int]], Viewing] = {}
    found_any = False

    with archive:
        # Later files win, so ratings.csv (the current rating) comes last.
        for name in ("watched.csv", "diary.csv", "ratings.csv"):
            if name not in archive.namelist():
                continue
            if archive.getinfo(name).file_size > MAX_CSV_BYTES:
                raise ConfigurationError(f"{name} is too large to be a Letterboxd export.")
            found_any = True

            text = archive.read(name).decode("utf-8-sig", errors="replace")
            for row in csv.DictReader(io.StringIO(text)):
                title = (row.get("Name") or "").strip()
                if not title:
                    continue
                year = _number(row.get("Year"), int)
                viewing = seen.setdefault((title.casefold(), year), Viewing(title=title, year=year))
                rating = _number(row.get("Rating"), float)
                if rating is not None:
                    viewing.rating = rating
                watched_on = row.get("Watched Date")
                if watched_on:
                    viewing.watched_on = max(watched_on, viewing.watched_on or "")

    if not found_any:
        raise ConfigurationError("No watch history in that ZIP. Upload the Letterboxd export.")

    return list(seen.values())
