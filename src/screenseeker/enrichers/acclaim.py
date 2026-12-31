"""
Who chose a film and what it won, from three public lists.

- Directors' ten favourite films, from Sight and Sound's 2022 poll.
- What directors and actors took from the Criterion Closet.
- Prizes, from Wikidata.

Whole lists are downloaded and compared with the library here, so none of these
sites learns what the household wants to watch. The lists are not ours to
republish, which is why the repository only holds their addresses.
"""

import csv
import io
import json
import re
import unicodedata
from typing import Callable, Iterable, NamedTuple, Optional

import requests

from ..exceptions import AcclaimError
from .matching import title_key

BALLOTS_URL = "https://raw.githubusercontent.com/ssitari/SightSoundNetwork/main/network.json"
CLOSET_URL = (
    "https://raw.githubusercontent.com/suoken/criterion-collection-stats/main"
    "/exports/picks_flat.csv"
)
WIKIDATA_URL = "https://query.wikidata.org/sparql"

# Far above the size of any of the lists, which are about 1 MB.
MAX_BYTES = 20 * 1024 * 1024


class Prize(NamedTuple):
    name: str  # Reads after "Won" and "Nominated for".
    nominations: bool = False  # Whether being nominated is worth telling.


# By Wikidata id, the most telling first. Nominations are left out where
# Wikidata lists only a few of them.
PRIZES = {
    "Q102427": Prize("the Oscar for Best Picture", True),
    "Q179808": Prize("the Palme d’Or in Cannes"),
    "Q209459": Prize("the Golden Lion in Venice"),
    "Q154590": Prize("the Golden Bear in Berlin"),
    "Q105304": Prize("the Oscar for Best International Film", True),
    "Q106800": Prize("the Oscar for Best Animated Film", True),
    "Q111332": Prize("the Oscar for Best Documentary", True),
    "Q103360": Prize("the Oscar for Best Director", True),
    "Q844804": Prize("the Grand Prix in Cannes"),
    "Q645595": Prize("the César for Best Film", True),
    "Q139184": Prize("the BAFTA for Best Film", True),
    "Q777921": Prize("the European Film Award for Best Film", True),
    "Q41417": Prize("the Oscar for Best Original Screenplay", True),
    "Q107258": Prize("the Oscar for Best Adapted Screenplay", True),
    "Q103916": Prize("the Oscar for Best Actor", True),
    "Q103618": Prize("the Oscar for Best Actress", True),
    "Q1467554": Prize("the Goya for Best Film", True),
    "Q1011509": Prize("the Golden Globe for Best Drama", True),
    "Q670282": Prize("the Golden Globe for Best Comedy or Musical", True),
    "Q900414": Prize("the César for Best Foreign Film", True),
    "Q2925687": Prize("the BAFTA for Best Film Not in English", True),
    "Q387380": Prize("the Golden Globe for Best Non-English Film", True),
    "Q2418096": Prize("the Goya for Best European Film", True),
    "Q153144": Prize("the César for Best Animated Film", True),
    "Q878902": Prize("the Golden Globe for Best Animated Film", True),
    "Q164200": Prize("the Jury Prize in Cannes"),
    "Q510175": Prize("Best Director in Cannes"),
    "Q978420": Prize("Best Screenplay in Cannes"),
    "Q664212": Prize("the Grand Jury Prize in Berlin"),
    "Q706031": Prize("Best Director in Berlin"),
    "Q1700510": Prize("the Golden Leopard in Locarno"),
    "Q24137": Prize("the César for Best Director", True),
    "Q106291": Prize("the Oscar for Best Supporting Actor", True),
    "Q106301": Prize("the Oscar for Best Supporting Actress", True),
    "Q131520": Prize("the Oscar for Best Cinematography", True),
    "Q488651": Prize("the Oscar for Best Original Score", True),
    "Q281939": Prize("the Oscar for Best Editing", True),
    "Q277751": Prize("the Oscar for Best Production Design", True),
    "Q277536": Prize("the Oscar for Best Costume Design", True),
    "Q393686": Prize("the Oscar for Best Visual Effects", True),
    "Q830079": Prize("the Oscar for Best Sound", True),
    "Q487136": Prize("the Oscar for Best Makeup", True),
}

# Letters that do not come apart into a plain letter and an accent.
_LETTERS = str.maketrans({"ł": "l", "ø": "o", "ı": "i", "đ": "d", "ß": "ss", "æ": "ae"})
# The poll abbreviates what every other list spells out.
_TITLES = {"mulhollanddr": "mulhollanddrive"}


class Fact(NamedTuple):
    """One line of a list. Prizes name the film by TMDB id, the others by title."""

    tmdb_id: Optional[int] = None
    title_key: Optional[str] = None
    year: Optional[int] = None
    directors: Optional[str] = None
    who: Optional[str] = None  # The person who chose the film.
    prize: Optional[str] = None  # A key of PRIZES.


def film_key(title: str) -> str:
    """`title_key`, for a title as any of the lists writes it."""
    key = title_key(title)
    return _TITLES.get(key, key)


def name_words(name: str) -> set[str]:
    """The words of a name without case or accents: "Bong Joon-ho" is "Bong Joon Ho"."""
    plain = unicodedata.normalize("NFKD", name.casefold().translate(_LETTERS))
    return set(re.findall(r"\w+", "".join(c for c in plain if not unicodedata.combining(c))))


def person_key(name: str) -> str:
    return " ".join(sorted(name_words(name)))


def _year(value: object) -> Optional[int]:
    found = re.search(r"\d{4}", str(value or ""))
    return int(found.group()) if found else None


# ==============================================================================
# Reading each list
# ==============================================================================


def parse_ballots(text: str) -> list[Fact]:
    """The directors' votes. The critics' are in the same file and left out."""
    data = json.loads(text)
    films = data["films"]
    return [
        Fact(
            title_key=film_key(film["t"]),
            year=_year(film["y"]),
            directors=film["d"],
            who=voter["n"],
        )
        for voter in data["voters"]
        if voter["ty"] == "d"
        for film in (films[index] for index in voter["f"])
    ]


def _guests(names: Iterable[str]) -> dict[str, str]:
    """
    Tidy the names of one visit: "Barry Jenkins’s  Closet Picks" is Barry Jenkins.

    "Josh and Benny Safdie" arrives as "Josh" and "Benny Safdie", so a lone
    first name takes the surname of the other guest.
    """
    tidy = {n: re.sub(r"[’']s?\s+closet picks.*$", "", n.strip(), flags=re.I) for n in names}
    surname = next((n.split()[-1] for n in tidy.values() if " " in n), None)
    if surname and len(tidy) > 1:
        tidy = {raw: n if " " in n else f"{n} {surname}" for raw, n in tidy.items()}
    return tidy


def parse_closet(text: str) -> list[Fact]:
    rows = list(csv.DictReader(io.StringIO(text)))
    visits: dict[str, set[str]] = {}
    for row in rows:
        visits.setdefault(row["session"], set()).add(row["celebrity"])
    guests = {session: _guests(names) for session, names in visits.items()}
    return [
        Fact(
            title_key=film_key(row["film"]),
            year=_year(row["year"]),
            directors=row["director"],
            who=guests[row["session"]][row["celebrity"]],
        )
        for row in rows
    ]


def parse_prizes(text: str) -> list[Fact]:
    return [
        Fact(tmdb_id=int(row["film"]), prize=row["prize"].rsplit("/", 1)[-1])
        for row in csv.DictReader(io.StringIO(text))
        if row["film"].isdigit()
    ]


def _prize_query(relation: str, prizes: Iterable[str]) -> str:
    # P4947 is a film's TMDB id. Each prize is named because asking for every
    # prize there is takes longer than Wikidata allows.
    values = " ".join(f"wd:{prize}" for prize in prizes)
    return (
        "SELECT DISTINCT ?film ?prize WHERE { "
        f"VALUES ?prize {{ {values} }} ?item wdt:{relation} ?prize ; wdt:P4947 ?film }}"
    )


# ==============================================================================
# Downloading
# ==============================================================================


def _download(url: str, params: Optional[dict] = None) -> str:
    headers = {"User-Agent": "ScreenSeeker/1.0"}
    if params:
        headers["Accept"] = "text/csv"
    try:
        with requests.get(url, params=params, headers=headers, timeout=60, stream=True) as response:
            if response.status_code != 200:
                raise AcclaimError(f"The list answered {response.status_code}")
            body = bytearray()
            for chunk in response.iter_content(64 * 1024):
                body += chunk
                if len(body) > MAX_BYTES:
                    raise AcclaimError("The list is far larger than expected")
    except requests.RequestException as exc:
        raise AcclaimError(f"No answer ({type(exc).__name__})") from exc
    return body.decode("utf-8-sig", errors="replace")


def _read(parse: Callable[[str], list[Fact]], url: str, params: Optional[dict] = None):
    text = _download(url, params)
    try:
        return parse(text)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, csv.Error) as exc:
        raise AcclaimError("The list could not be read") from exc


def fetch_ballots() -> list[Fact]:
    return _read(parse_ballots, BALLOTS_URL)


def fetch_closet() -> list[Fact]:
    return _read(parse_closet, CLOSET_URL)


def fetch_prizes_won() -> list[Fact]:
    return _read(parse_prizes, WIKIDATA_URL, {"query": _prize_query("P166", PRIZES)})


def fetch_prize_nominations() -> list[Fact]:
    told = [key for key, prize in PRIZES.items() if prize.nominations]
    return _read(parse_prizes, WIKIDATA_URL, {"query": _prize_query("P1411", told)})
