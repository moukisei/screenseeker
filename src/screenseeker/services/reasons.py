"""
Reasons to watch a film: who loves it, whose work it is, what it won and how it
was received.

`refresh` downloads the lists, from the discover job. `for_films` only reads,
and gives each film at most two reasons of different kinds, the best first. A
film nothing good is known about gets none.
"""

import json
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Callable, NamedTuple, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..database.models import DiscoverSeed, Film, FilmFact, Member, WatchedFilm
from ..enrichers import acclaim
from ..enrichers.acclaim import AUDIENCE_PRIZE, PRIZES, film_key, name_words, person_key
from ..enrichers.matching import DOUBTFUL_MATCHES
from ..exceptions import AcclaimError
from ..logger import get_logger
from .obama import FAVOURITES

logger = get_logger(__name__)

BALLOTS, CLOSET = "ballots", "closet"
WON, NOMINATED = "won", "nominated"
GREATEST, BEST_OF_YEAR, CAHIERS = "greatest", "best_of_year", "cahiers"
SOURCES: dict[str, Callable[[], list[acclaim.Fact]]] = {
    BALLOTS: acclaim.fetch_ballots,
    CLOSET: acclaim.fetch_closet,
    WON: acclaim.fetch_prizes_won,
    NOMINATED: acclaim.fetch_prize_nominations,
    GREATEST: acclaim.fetch_greatest,
    BEST_OF_YEAR: acclaim.fetch_best_of_years,
    CAHIERS: acclaim.fetch_cahiers,
}

REFRESH_DAYS = 7
# Rated from here, a film vouches for its director and its actors.
LOVED_FROM = 4.0
# One good film says little about an actor: it takes this many.
ACTOR_FILMS = 2
# So many directors choosing a film says something even if we know none of them.
MANY_DIRECTORS = 5
MAX_REASONS = 2
# A rating on TMDB counts from here, once enough people gave one.
ACCLAIMED_FROM = 8.0
ENOUGH_VOTES = 1000

# Two people share this name, and TMDB's most famous one is the actor. The
# Criterion Closet's guest is the director.
NOT_ACTORS = {person_key("Steve McQueen")}


class Reason(NamedTuple):
    text: str
    detail: Optional[str] = None  # What backs it up, shown where there is room.


# ==============================================================================
# Refreshing: the half that goes online
# ==============================================================================


def refresh(session: Session) -> list[str]:
    """
    Download the lists that are a week old, and return what went wrong.

    A list is replaced only by one of at least half its size. When a source is
    down, moved or broken, the last good copy stays.
    """
    failures = []
    now = datetime.now(UTC).replace(tzinfo=None)
    known = {
        source: (fetched_at, count)
        for source, fetched_at, count in session.query(
            FilmFact.source, func.max(FilmFact.fetched_at), func.count()
        ).group_by(FilmFact.source)
    }
    session.commit()  # No transaction stays open during the download.

    for source, fetch in SOURCES.items():
        fetched_at, count = known.get(source, (None, 0))
        if fetched_at and fetched_at > now - timedelta(days=REFRESH_DAYS):
            continue
        try:
            facts = fetch()
            if not facts or len(facts) < count / 2:
                raise AcclaimError(f"Only {len(facts)} lines, there were {count}")
            session.query(FilmFact).filter(FilmFact.source == source).delete()
            session.add_all(
                FilmFact(source=source, fetched_at=now, **fact._asdict()) for fact in facts
            )
            session.commit()
        except Exception as exc:  # noqa: BLE001 - reported; the old list stays
            session.rollback()
            logger.warning(f"List '{source}' not updated: {exc}")
            failures.append(f"List of reasons ({source}): {exc}")
    return failures


# ==============================================================================
# Reading
# ==============================================================================


class _Loved(NamedTuple):
    """A film we rated highly, vouching for one of the people who made it."""

    name: str  # The person, as TMDB writes it.
    rating: float
    title: str
    tmdb_id: int
    rated_by: str


class _People:
    """The directors and actors of the films the household rated highly."""

    def __init__(self, session: Session, traits: dict[int, dict]):
        names = dict(session.query(Member.id, Member.display_name).tuples().all())
        self._loved: dict[tuple[str, str], list[_Loved]] = defaultdict(list)
        rows = session.query(WatchedFilm).filter(
            WatchedFilm.tmdb_id.isnot(None), WatchedFilm.rating >= LOVED_FROM
        )
        for row in rows:
            rated_by = "you" if len(names) == 1 else names[row.member_id]
            for role in ("director", "actor"):
                for _, name in traits.get(row.tmdb_id or 0, {}).get(role, []):
                    self._loved[role, person_key(name)].append(
                        _Loved(name, row.rating or 0, row.title, row.tmdb_id or 0, rated_by)
                    )

    def films(self, role: str, name: str, *, besides: Optional[int]) -> list[_Loved]:
        """
        The films that make this person someone we like, our favourite first.

        None for an actor with too few of them. `besides` is the film the
        reason is for, which cannot vouch for itself.
        """
        rated = self._loved.get((role, person_key(name)), [])
        ranked = sorted(rated, key=lambda f: (-f.rating, f.title, f.rated_by))
        best: dict[int, _Loved] = {}  # One line per film, whoever rated it.
        for film in ranked:
            if film.tmdb_id != besides:
                best.setdefault(film.tmdb_id, film)
        enough = role != "actor" or len(best) >= ACTOR_FILMS
        return list(best.values()) if enough else []


def _gave(film: _Loved) -> str:
    return f"{film.title}, which {film.rated_by} gave {film.rating:g}"


def _gave_two(films: list[_Loved]) -> str:
    first, second = films[:2]
    start = f"{first.rated_by[:1].upper()}{first.rated_by[1:]} gave"
    again = "" if first.rated_by == second.rated_by else f"{second.rated_by} gave "
    return (
        f"{start} {first.rating:g} to {first.title} and {again}{second.rating:g} to {second.title}"
    )


def _of(name: str) -> str:
    return f"{name}’" if name.endswith("s") else f"{name}’s"


def _keys(film: Film) -> set[str]:
    """Every way a list may write the title, "Summer of Soul (...or, When ...)" included."""
    titles = [t for t in (film.letterboxd_title, film.tmdb_title) if t]
    titles += [short for t in titles if (short := re.sub(r"\s*\(.*\)", "", t).strip())]
    return {film_key(t) for t in titles}


def _same_film(film: Film, directors: list[str], fact: FilmFact) -> bool:
    """Whether a line with this film's title is about it, and not a namesake."""
    years = [y for y in (film.letterboxd_year, film.tmdb_year) if y]
    if not years or not fact.year:
        return False
    apart = min(abs(y - fact.year) for y in years)
    if directors and fact.directors:
        listed = name_words(fact.directors)
        return apart <= 3 and any(name_words(name) & listed for name in directors)
    return apart <= 1


def _choosers(facts: list[FilmFact], directors: list[str]) -> list[str]:
    """Who chose the film, each once, leaving out whoever made it."""
    makers = {person_key(name) for name in directors}
    chosen = {person_key(f.who): f.who for f in facts if f.who}
    return [name for key, name in chosen.items() if key not in makers]


def _best_known(
    names: list[str], role: str, people: _People, besides: Optional[int]
) -> list[list[_Loved]]:
    """The films of each of these people we like, our best rated film leading."""
    known = [films for name in names if (films := people.films(role, name, besides=besides))]
    return sorted(known, key=lambda films: -films[0].rating)


def _also(known: list[list[_Loved]]) -> str:
    if len(known) < 2:
        return ""
    more = len(known) - 2
    others = f" and {more} other{'' if more == 1 else 's'} you like" if more else ""
    return f". Also chosen by {known[1][0].name}{others}"


def _loved_by_someone(
    film: Film, directors: list[str], facts: dict[str, list[FilmFact]], people: _People
) -> Optional[Reason]:
    voters = _choosers(facts[BALLOTS], directors)
    if known := _best_known(voters, "director", people, film.tmdb_id):
        return Reason(
            f"One of {_of(known[0][0].name)} ten favourite films",
            f"Director of {_gave(known[0][0])}{_also(known)}",
        )

    guests = _choosers(facts[CLOSET], directors)
    if known := _best_known(guests, "director", people, film.tmdb_id):
        detail = f"Director of {_gave(known[0][0])}"
    elif known := _best_known(
        [g for g in guests if person_key(g) not in NOT_ACTORS], "actor", people, film.tmdb_id
    ):
        detail = _gave_two(known[0])
    if known:
        return Reason(
            f"Picked by {known[0][0].name} in the Criterion Closet", f"{detail}{_also(known)}"
        )

    if year := _obama_year(film):
        return Reason(f"One of Barack Obama’s favourite films of {year}")

    if len(voters) >= MANY_DIRECTORS:
        return Reason(
            f"In the ten favourites of {len(voters)} directors",
            "From Sight and Sound’s 2022 poll",
        )
    return None


def _obama_year(film: Film) -> Optional[int]:
    keys = _keys(film)
    years = [y for y in (film.letterboxd_year, film.tmdb_year) if y]
    for listed, titles in FAVOURITES.items():
        # He sees some films a year or two after their premiere, never before.
        if any(0 <= listed - y <= 2 for y in years) and keys & {film_key(t) for t in titles}:
            return listed
    return None


def _director(film: Film, directors: list[str], people: _People) -> Optional[Reason]:
    if known := _best_known(directors, "director", people, film.tmdb_id):
        loved = known[0][0]
        return Reason(f"Directed by {loved.name}", f"Director of {_gave(loved)}")
    return None


def _actor(film: Film, actors: list[str], people: _People) -> Optional[Reason]:
    if known := _best_known(actors, "actor", people, film.tmdb_id):
        return Reason(f"With {known[0][0].name}", _gave_two(known[0]))
    return None


def _prize(facts: dict[str, list[FilmFact]]) -> Optional[Reason]:
    order = list(PRIZES)
    for source, verb in ((WON, "Won"), (NOMINATED, "Nominated for")):
        prizes = [f.prize for f in facts[source] if f.prize in PRIZES]
        if prizes:
            return Reason(f"{verb} {PRIZES[min(prizes, key=order.index)].name}")
    return None


def _critics(facts: dict[str, list[FilmFact]]) -> Optional[Reason]:
    def best(source: str) -> Optional[FilmFact]:
        return min(facts[source], key=lambda fact: fact.place or 0, default=None)

    if fact := best(GREATEST):
        return Reason(
            "Among the 100 greatest films of all time",
            f"Number {fact.place} in Sight and Sound’s 2022 critics’ poll",
        )
    if fact := best(BEST_OF_YEAR):
        return Reason(
            f"Among critics’ best films of {fact.year}",
            f"Number {fact.place} in Sight and Sound’s poll",
        )
    if fact := best(CAHIERS):
        return Reason(f"Number {fact.place} in Cahiers du Cinéma’s top 10 of {fact.year}")
    return None


def _viewers(film: Film, facts: dict[str, list[FilmFact]]) -> Optional[Reason]:
    if any(fact.prize == AUDIENCE_PRIZE for fact in facts[WON]):
        return Reason("Won the audience prize in Toronto")
    rating, votes = film.vote_average or 0, film.vote_count or 0
    if rating >= ACCLAIMED_FROM and votes >= ENOUGH_VOTES:
        return Reason(f"Rated {rating:.1f} by {votes:,} viewers", "On TMDB")
    return None


def for_films(session: Session, film_ids: list[int]) -> dict[int, list[Reason]]:
    """
    The reasons per film. A fixed number of queries, however many films.

    A film whose TMDB match is in doubt has none: they could be another film's.
    """
    films = [
        film
        for film in session.query(Film).filter(Film.id.in_(film_ids), Film.tmdb_id.isnot(None))
        if film.match_confidence not in DOUBTFUL_MATCHES
    ]
    if not films:
        return {}

    traits = {
        tmdb_id: json.loads(text)
        for tmdb_id, text in session.query(DiscoverSeed.tmdb_id, DiscoverSeed.traits)
    }
    people = _People(session, traits)
    by_title: dict[str, list[FilmFact]] = defaultdict(list)
    by_id: dict[int, list[FilmFact]] = defaultdict(list)
    keys = {key for film in films for key in _keys(film)}
    for fact in session.query(FilmFact).filter(FilmFact.title_key.in_(keys)):
        by_title[fact.title_key].append(fact)
    for fact in session.query(FilmFact).filter(FilmFact.tmdb_id.in_([f.tmdb_id for f in films])):
        by_id[fact.tmdb_id].append(fact)

    found = {}
    for film in films:
        made_of = traits.get(film.tmdb_id, {})
        directors = [name for _, name in made_of.get("director", [])]
        actors = [name for _, name in made_of.get("actor", [])]
        facts: dict[str, list[FilmFact]] = defaultdict(list)
        for fact in by_id[film.tmdb_id]:
            facts[fact.source].append(fact)
        for key in _keys(film):
            for fact in by_title[key]:
                if _same_film(film, directors, fact):
                    facts[fact.source].append(fact)

        reasons = (
            _loved_by_someone(film, directors, facts, people),
            _director(film, directors, people),
            _prize(facts),
            _critics(facts),
            _actor(film, actors, people),
            _viewers(film, facts),
        )
        if best := [reason for reason in reasons if reason][:MAX_REASONS]:
            found[film.id] = best
    return found
