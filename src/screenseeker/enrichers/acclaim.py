"""
Who chose a film and what it won, from public lists.

- Directors' ten favourite films, from Sight and Sound's 2022 poll.
- What directors and actors took from the Criterion Closet.
- Prizes, from Wikidata.
- The critics' 100 greatest films and best films of each year, from Sight and
  Sound, and the yearly top 10 of Cahiers du Cinéma, from Wikipedia.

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
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from ..exceptions import AcclaimError
from .matching import title_key

BALLOTS_URL = "https://raw.githubusercontent.com/ssitari/SightSoundNetwork/main/network.json"
CLOSET_URL = (
    "https://raw.githubusercontent.com/suoken/criterion-collection-stats/main"
    "/exports/picks_flat.csv"
)
YEARLY_URL = "https://raw.githubusercontent.com/ssitari/SightSoundAnnualPolls/main/data/"
CAHIERS_URL = "https://en.wikipedia.org/w/index.php"
CAHIERS_PAGE = "Cahiers du Cinéma's Annual Top 10 Lists"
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

# Voted by the public in Toronto, so not one of the prizes above.
AUDIENCE_PRIZE = "Q39087364"

GREATEST = 100  # The poll names this many; files list every film with a vote.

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
    prize: Optional[str] = None  # A key of PRIZES, or AUDIENCE_PRIZE.
    place: Optional[int] = None  # On a critics' list. `year` is then the list's year.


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


def parse_greatest(text: str) -> list[Fact]:
    """The critics' poll, from the same file as the directors' ballots."""
    films = json.loads(text)["films"]
    votes = [film["cv"] for film in films]
    places = [1 + sum(other > count for other in votes) for count in votes]
    return [
        Fact(
            title_key=film_key(film["t"]),
            year=_year(film["y"]),
            directors=film["d"],
            place=place,
        )
        for film, place in zip(films, places, strict=True)
        if place <= GREATEST
    ]


def parse_year(text: str) -> list[Fact]:
    """The 50 best films of one year. The others in the file have no place."""
    poll = json.loads(text)
    return [
        Fact(
            title_key=film_key(film["t"]),
            year=int(poll["year"]),
            directors=film["d"],
            place=int(film["r"]),
        )
        for film in poll["films"]
        if film.get("r")
    ]


def _plain(wikitext: str) -> str:
    """What a reader sees of a table cell: no link targets, notes or cell options."""
    text = re.sub(r"<ref[^>]*/>|<ref.*?</ref>|<[^>]+>", "", wikitext, flags=re.S)
    text = re.sub(r"\[\[(?:[^]|]*\|)?([^]]*)\]\]", r"\1", text)
    return re.sub(r"^\s*(?:\w+\s*=\s*\S+\s*)+\|", "", text).strip()


def parse_cahiers(text: str) -> list[Fact]:
    """
    The yearly lists out of the page's source.

    A film has its rank in a header cell, then an English and an original title,
    or one title across both columns, then the directors. Each title is a line of
    its own, as either can be the one we know the film by.
    """
    facts = []
    year: Optional[int] = None
    place, sharing = 0, 0  # The rank, and how many more rows it spans: ties share one.
    for row in re.split(r"\n\|-[^\n]*", text):
        if heading := re.search(r"^!\s*colspan[^|]*\|\s*(\w[^\n<]*)", row, flags=re.M):
            # "2010s" heads the best of a decade, which is another list.
            name = heading.group(1).strip()
            year = int(name) if re.fullmatch(r"\d{4}", name) else None
            continue
        if rank := re.match(r"\s*!([^\n]*?)(\d+)\.?[ \t]*\n", row):
            place = int(rank.group(2))
            span = re.search(r"rowspan\D*(\d+)", rank.group(1))
            sharing = int(span.group(1)) - 1 if span else 0
            row = row[rank.end() - 1 :]
        elif sharing:
            sharing -= 1
        else:
            continue
        if year is None:
            continue
        cells = [c for c in re.split(r"\n\||\|\|", row) if c.strip()]
        columns = 1 if "colspan" in cells[0] else 2
        if len(cells) <= columns:
            continue
        for cell in cells[:columns]:
            for title in re.findall(r"''+(.+?)''+", _plain(cell)):
                facts.append(
                    Fact(
                        title_key=film_key(title),
                        year=year,
                        directors=_plain(cells[columns]),
                        place=place,
                    )
                )
    return facts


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


def _http() -> requests.Session:
    """Wikidata in particular is now and then too busy for a moment."""
    session = requests.Session()
    busy = Retry(total=3, backoff_factor=2, status_forcelist=(429, 502, 503, 504))
    session.mount("https://", HTTPAdapter(max_retries=busy))
    return session


def _download(url: str, params: Optional[dict] = None) -> str:
    headers = {"User-Agent": "ScreenSeeker/1.0"}
    if url == WIKIDATA_URL:
        headers["Accept"] = "text/csv"
    try:
        with _http().get(url, params=params, headers=headers, timeout=60, stream=True) as response:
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


def _read[T](parse: Callable[[str], list[T]], url: str, params: Optional[dict] = None) -> list[T]:
    text = _download(url, params)
    try:
        return parse(text)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, csv.Error) as exc:
        raise AcclaimError("The list could not be read") from exc


def fetch_ballots() -> list[Fact]:
    return _read(parse_ballots, BALLOTS_URL)


def fetch_greatest() -> list[Fact]:
    return _read(parse_greatest, BALLOTS_URL)


def fetch_best_of_years() -> list[Fact]:
    years = _read(
        lambda text: [int(y["year"]) for y in json.loads(text)], f"{YEARLY_URL}years.json"
    )
    return [fact for y in years for fact in _read(parse_year, f"{YEARLY_URL}network-{y}.json")]


def fetch_cahiers() -> list[Fact]:
    return _read(parse_cahiers, CAHIERS_URL, {"title": CAHIERS_PAGE, "action": "raw"})


def fetch_closet() -> list[Fact]:
    return _read(parse_closet, CLOSET_URL)


def fetch_prizes_won() -> list[Fact]:
    return _read(
        parse_prizes, WIKIDATA_URL, {"query": _prize_query("P166", [*PRIZES, AUDIENCE_PRIZE])}
    )


def fetch_prize_nominations() -> list[Fact]:
    told = [key for key, prize in PRIZES.items() if prize.nominations]
    return _read(parse_prizes, WIKIDATA_URL, {"query": _prize_query("P1411", told)})
