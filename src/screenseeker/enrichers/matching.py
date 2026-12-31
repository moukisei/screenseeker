"""
Deciding which TMDB film a Letterboxd title refers to.

Letterboxd usually dates a film by its festival premiere and TMDB by its
release, so the right film is often a year away while an unrelated one sits in
the exact year. Neither the year nor TMDB's own ordering can decide alone.
"""

import unicodedata
from math import log10
from typing import Optional

# Levels of match_confidence. A settled match is kept as it is on refresh; a
# doubtful one is searched again and shown to a person to confirm.
MANUAL_MATCH = "manual"  # Chosen by a person; nothing automatic may change it.
GOOD_MATCHES = ("exact", "high")
SETTLED_MATCHES = (MANUAL_MATCH, *GOOD_MATCHES)
DOUBTFUL_MATCHES = ("medium", "low", "none")

# Votes on TMDB beyond which a film is not the obscure namesake of another.
WELL_KNOWN = 50


def title_key(title: str) -> str:
    """The title without case, accents, spacing or punctuation."""
    folded = unicodedata.normalize("NFKD", title.casefold().replace("&", " and "))
    key = "".join(c for c in folded if c.isalnum())
    # Recomposed so that scripts NFKD takes apart read the same everywhere.
    return unicodedata.normalize("NFC", key) or title.strip()


def _title_fit(wanted: str, found: str) -> str:
    """How a title relates to the one wanted: same, extended, partial or none."""
    key, other = title_key(wanted), title_key(found)
    if key == other:
        return "same"
    # "Precious" is listed as "Precious: Based on the Novel ...".
    if ":" in found and key == title_key(found.split(":", 1)[0]):
        return "extended"
    return "partial" if key in other or other in key else "none"


def confidence(
    title: str, year: Optional[int], found_titles: list[str], found_year: Optional[int]
) -> str:
    """How sure we are that this is the film: exact, high, medium or low."""
    fits = {_title_fit(title, found) for found in found_titles if found}
    near = year is not None and found_year is not None and abs(found_year - year) <= 1

    if "same" in fits:
        if year is None or found_year == year:
            return "exact"
        return "high" if near else "medium"
    if "extended" in fits:
        return "high" if near else "medium"
    return "medium" if "partial" in fits else "low"


def _year(movie: dict) -> Optional[int]:
    released = movie.get("release_date") or ""
    return int(released[:4]) if released[:4].isdigit() else None


def _titles(movie: dict) -> list[str]:
    return [movie.get("title") or "", movie.get("original_title") or ""]


def best_match(title: str, year: Optional[int], movies: list[dict]) -> Optional[tuple[dict, str]]:
    """
    The search result that fits best, with its confidence. None if none fits.

    Among good fits, being a year out or carrying a longer title costs as much
    as a tenfold difference in votes. That lets a well-known film beat a short
    that happens to share its name and year, but not a comparable film.
    """

    def score(item: tuple[dict, str]) -> tuple[bool, float]:
        movie, level = item
        found_year = _year(movie)
        years_out = abs(found_year - year) if year and found_year else 0
        exact_title = any(_title_fit(title, t) == "same" for t in _titles(movie) if t)
        votes = log10((movie.get("vote_count") or 0) + 1)
        return level in GOOD_MATCHES, votes - years_out - (0 if exact_title else 1)

    rated = [(m, confidence(title, year, _titles(m), _year(m))) for m in movies]
    fitting = [item for item in rated if item[1] != "low"]
    return max(fitting, key=score) if fitting else None
