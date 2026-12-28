"""
Suggesting films nobody has asked for yet, as rows that each state a reason.

"Because you liked Heat", "More from Michael Mann". There is no score: a row is
one list from TMDB, minus what has been seen or listed.

`build` is the slow half and talks to TMDB from a background job. `shelves`
only reads.
"""

import json
import random
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Callable, Literal, NamedTuple, Optional

from sqlalchemy.orm import Session

from .. import settings
from ..database.models import (
    DiscoverFilm,
    DiscoverHidden,
    DiscoverList,
    DiscoverOffer,
    DiscoverSeed,
    Film,
    Member,
    WatchedFilm,
    WatchlistEntry,
)
from ..enrichers.provider_names import fold
from ..enrichers.tmdb_enricher import TMDBEnricher
from ..enrichers.watch_strategy import WatchOption, WatchStrategyAnalyzer
from ..logger import get_logger
from .library import IS_WANTED
from .models import OfferOut, poster_url
from .watch import reachable_countries

logger = get_logger(__name__)

# Called with (completed, total, message).
ProgressCallback = Callable[[int, int, str], None]

Show = Literal["all", "tonight", "reachable"]

# Films rated below this never start a row.
LIKED_FROM = 3.0
# Films with fewer TMDB votes are too obscure to suggest.
MIN_VOTES = 200
ROW_SIZE = 10

REFRESH_DAYS = 30
# How many of someone's people and themes, per role, get a list fetched.
TRAITS_PER_ROLE = 15
# Availability lookups per run; the rest follow on later runs.
CHECKS_PER_RUN = 1500


class Role(NamedTuple):
    title: str  # Row heading, formatted with the name.
    minimum: int  # Liked films needed before the name earns a row.
    rows: int  # Rows of this kind per page.


ROLES = {
    "director": Role("More from {}", 2, 2),
    "actor": Role("More with {}", 3, 2),
    "writer": Role("Written by {}", 2, 1),
    "composer": Role("Music by {}", 3, 1),
    "camera": Role("Shot by {}", 3, 1),
    "theme": Role("Films about {}", 3, 2),
}
JOBS = {
    "director": {"Director"},
    "writer": {"Screenplay", "Writer"},
    "composer": {"Original Music Composer"},
    "camera": {"Director of Photography"},
}
# Keywords that describe a production rather than a subject.
DULL_THEMES = {
    "based on novel or book",
    "based on true story",
    "aftercreditsstinger",
    "duringcreditsstinger",
    "woman director",
    "sequel",
    "remake",
    "independent film",
}
# TMDB genre ids: documentary and TV movie.
SKIPPED_GENRES = {99, 10770}


# ==============================================================================
# What each person likes, and what to leave out
# ==============================================================================


class Taste(NamedTuple):
    name: str
    liked: list[int]  # TMDB ids that may start a row.
    wanted: list[int]  # On the watchlist.


def _tastes(session: Session, member_ids: tuple[int, ...]) -> list[Taste]:
    members = session.query(Member).order_by(Member.id)
    if member_ids:
        members = members.filter(Member.id.in_(member_ids))

    tastes = []
    for member in members.all():
        watched = session.query(WatchedFilm.tmdb_id, WatchedFilm.rating).filter(
            WatchedFilm.member_id == member.id, WatchedFilm.tmdb_id.isnot(None)
        )
        rows = watched.order_by(WatchedFilm.tmdb_id).all()
        # Someone who never rates still gets rows; otherwise unrated is unknown.
        rates = any(rating is not None for _, rating in rows)
        liked = [
            tmdb_id
            for tmdb_id, rating in rows
            if not rates or (rating is not None and rating >= LIKED_FROM)
        ]
        wanted = [
            tmdb_id
            for (tmdb_id,) in session.query(Film.tmdb_id)
            .join(WatchlistEntry, WatchlistEntry.film_id == Film.id)
            .filter(
                WatchlistEntry.member_id == member.id,
                WatchlistEntry.removed_at.is_(None),
                Film.tmdb_id.isnot(None),
            )
            .order_by(Film.tmdb_id)
        ]
        tastes.append(Taste(member.display_name, liked, wanted))
    return tastes


def _excluded(session: Session, member_ids: tuple[int, ...]) -> tuple[set, set]:
    """Seen, hidden or already in the library, as (tmdb ids, (title, year) keys)."""
    watched = session.query(WatchedFilm.tmdb_id, WatchedFilm.title, WatchedFilm.year)
    hidden = session.query(DiscoverHidden.tmdb_id)
    if member_ids:
        watched = watched.filter(WatchedFilm.member_id.in_(member_ids))
        hidden = hidden.filter(DiscoverHidden.member_id.in_(member_ids))
    library_films = session.query(Film.tmdb_id, Film.letterboxd_title, Film.letterboxd_year).filter(
        IS_WANTED
    )

    ids = {tmdb_id for (tmdb_id,) in hidden.all()}
    titles = set()
    for tmdb_id, title, year in [*watched.all(), *library_films.all()]:
        if tmdb_id:
            ids.add(tmdb_id)
        titles.add((fold(title), year))
    return ids, titles


def _traits(session: Session) -> dict[int, dict]:
    return {
        row.tmdb_id: json.loads(row.traits)
        for row in session.query(DiscoverSeed.tmdb_id, DiscoverSeed.traits)
    }


def _favourites(liked: list[int], traits: dict[int, dict], role: str) -> list[tuple[int, str]]:
    """The people or themes behind enough of these films, most frequent first."""
    counts: Counter = Counter()
    for tmdb_id in liked:
        counts.update({(i, name) for i, name in traits.get(tmdb_id, {}).get(role, [])})
    enough = [(key, n) for key, n in counts.items() if n >= ROLES[role].minimum]
    enough.sort(key=lambda item: (-item[1], item[0]))
    return [key for key, _ in enough[:TRAITS_PER_ROLE]]


# ==============================================================================
# Building: the half that talks to TMDB
# ==============================================================================


class BuildReport(NamedTuple):
    matched: int
    films: int
    lists: int
    checked: int
    failures: list[str]


def _aged(value: Optional[datetime], days: int) -> bool:
    if value is None:
        return True
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware < datetime.now(UTC) - timedelta(days=days)


def _each(session, items, label, work, on_progress, failures) -> int:
    """
    Run `work` on each item, committing one at a time.

    Short transactions keep SQLite writable for the web app, and an interrupted
    run keeps what it fetched.
    """
    done = 0
    for index, item in enumerate(items, start=1):
        try:
            work(item)
            session.commit()
            done += 1
        except Exception as exc:  # noqa: BLE001 - counted and reported
            session.rollback()
            logger.warning(f"{label} failed: {exc}")
            failures.append(f"{label}: {type(exc).__name__}")
        if on_progress:
            on_progress(index, len(items), label)
    return done


def _match_watched(session: Session, enricher: TMDBEnricher, on_progress, failures) -> int:
    """Give exported viewings a TMDB id, reusing what the library already knows."""
    known = {
        (fold(title), year): tmdb_id
        for title, year, tmdb_id in session.query(
            Film.letterboxd_title, Film.letterboxd_year, Film.tmdb_id
        ).filter(Film.tmdb_id.isnot(None))
    }
    rows = (
        session.query(WatchedFilm)
        .filter(WatchedFilm.tmdb_id.is_(None), WatchedFilm.searched_at.is_(None))
        .all()
    )

    def match(row: WatchedFilm) -> None:
        row.tmdb_id = known.get((fold(row.title), row.year)) or enricher.find_movie_id(
            row.title, row.year
        )
        row.searched_at = datetime.now(UTC)

    return _each(session, rows, "Matching watched films", match, on_progress, failures)


def _suggestable(movie: dict) -> bool:
    released = movie.get("release_date") or ""
    return (
        bool(movie.get("title"))
        and (movie.get("vote_count") or 0) >= MIN_VOTES
        and "" < released <= date.today().isoformat()
        and not SKIPPED_GENRES & set(movie.get("genre_ids") or [])
    )


def _save_list(session: Session, key: str, movies: list[dict]) -> None:
    """Store a row's films, keeping only the suggestable ones."""
    ids: list[int] = []
    for movie in movies:
        if movie["id"] in ids or not _suggestable(movie):
            continue
        ids.append(movie["id"])
        film = session.get(DiscoverFilm, movie["id"])
        if film is None:
            film = DiscoverFilm(tmdb_id=movie["id"])
            session.add(film)
        film.title = movie["title"]
        film.year = int(movie["release_date"][:4])
        film.poster_path = movie.get("poster_path")
        film.vote_average = movie.get("vote_average")
        film.vote_count = movie["vote_count"]
        session.flush()
    session.merge(DiscoverList(key=key, tmdb_ids=json.dumps(ids), fetched_at=datetime.now(UTC)))


def _parse_traits(bundle: dict) -> dict:
    credits = bundle.get("credits", {})
    crew = credits.get("crew", [])
    traits = {
        role: [[p["id"], p["name"]] for p in crew if p.get("job") in jobs]
        for role, jobs in JOBS.items()
    }
    traits["actor"] = [[p["id"], p["name"]] for p in credits.get("cast", [])[:5]]
    traits["theme"] = [
        [k["id"], k["name"]]
        for k in bundle.get("keywords", {}).get("keywords", [])
        if k["name"] not in DULL_THEMES
    ]
    return traits


def _fetch_films(session: Session, enricher: TMDBEnricher, on_progress, failures) -> int:
    """Traits and the "because you liked it" list for every liked or listed film."""
    fetched = dict(session.query(DiscoverSeed.tmdb_id, DiscoverSeed.fetched_at).tuples().all())
    seeds = {i for taste in _tastes(session, ()) for i in [*taste.liked, *taste.wanted]}
    stale = sorted(i for i in seeds if _aged(fetched.get(i), REFRESH_DAYS))

    def fetch(tmdb_id: int) -> None:
        bundle = enricher.movie_bundle(tmdb_id) or {}
        session.merge(
            DiscoverSeed(
                tmdb_id=tmdb_id,
                title=bundle.get("title") or str(tmdb_id),
                traits=json.dumps(_parse_traits(bundle)),
                fetched_at=datetime.now(UTC),
            )
        )
        _save_list(session, f"film:{tmdb_id}", bundle.get("recommendations", {}).get("results", []))

    return _each(session, stale, "Reading your films", fetch, on_progress, failures)


def _person_films(credits: dict, role: str) -> list[dict]:
    if role == "actor":
        movies = [
            m
            for m in credits.get("cast", [])
            # Leading parts only: no cameos, no appearances as themselves.
            if m.get("order", 99) < 8 and "self" not in (m.get("character") or "").lower()
        ]
    else:
        movies = [m for m in credits.get("crew", []) if m.get("job") in JOBS[role]]
    return sorted(movies, key=lambda m: -(m.get("vote_average") or 0))


def _fetch_lists(session: Session, enricher: TMDBEnricher, on_progress, failures) -> int:
    """The films behind each favourite person's or theme's row."""
    traits = _traits(session)
    fetched = dict(session.query(DiscoverList.key, DiscoverList.fetched_at).tuples().all())

    wanted: dict[tuple[str, int], set[str]] = defaultdict(set)
    for taste in _tastes(session, ()):
        for role in ROLES:
            for ident, _ in _favourites(taste.liked, traits, role):
                if _aged(fetched.get(f"{role}:{ident}"), REFRESH_DAYS):
                    kind = "theme" if role == "theme" else "person"
                    wanted[(kind, ident)].add(role)

    def fetch(item: tuple[tuple[str, int], set[str]]) -> None:
        (kind, ident), roles = item
        if kind == "theme":
            _save_list(session, f"theme:{ident}", enricher.keyword_movies(ident, MIN_VOTES))
            return
        credits = enricher.person_credits(ident) or {}
        for role in roles:
            _save_list(session, f"{role}:{ident}", _person_films(credits, role))

    return _each(
        session, list(wanted.items()), "Reading filmographies", fetch, on_progress, failures
    )


def _check_availability(session: Session, enricher: TMDBEnricher, on_progress, failures) -> int:
    """Never-checked films first, those in the most rows leading."""
    listed: Counter = Counter()
    for (ids,) in session.query(DiscoverList.tmdb_ids):
        listed.update(json.loads(ids)[: ROW_SIZE * 2])

    checked = dict(session.query(DiscoverFilm.tmdb_id, DiscoverFilm.checked_at).tuples().all())
    seen, _ = _excluded(session, ())
    stale = [
        i
        for i in listed
        if i in checked and i not in seen and _aged(checked[i], settings.CACHE_TTL_DAYS)
    ]
    stale.sort(key=lambda i: (checked[i] is not None, -listed[i], i))

    def check(tmdb_id: int) -> None:
        result = enricher.enrich_by_id(tmdb_id)
        if not result.success:
            raise LookupError(result.error_message)
        session.query(DiscoverOffer).filter(DiscoverOffer.tmdb_id == tmdb_id).delete()
        for offer in result.streaming_offers:
            session.add(
                DiscoverOffer(
                    tmdb_id=tmdb_id,
                    country_code=offer.country_code,
                    country_name=offer.country_name,
                    provider_id=offer.provider_id,
                    provider_name=offer.provider_name,
                    monetization_type=offer.offer_type,
                    streaming_url=offer.streaming_url,
                    logo_path=offer.logo_path,
                )
            )
        session.get(DiscoverFilm, tmdb_id).checked_at = datetime.now(UTC)

    return _each(
        session, stale[:CHECKS_PER_RUN], "Checking availability", check, on_progress, failures
    )


def build(
    session: Session, enricher: TMDBEnricher, on_progress: Optional[ProgressCallback] = None
) -> BuildReport:
    """Bring history matches, row lists and availability up to date."""
    failures: list[str] = []
    matched = _match_watched(session, enricher, on_progress, failures)
    films = _fetch_films(session, enricher, on_progress, failures)
    lists = _fetch_lists(session, enricher, on_progress, failures)
    checked = _check_availability(session, enricher, on_progress, failures)
    return BuildReport(matched, films, lists, checked, failures)


# ==============================================================================
# Reading
# ==============================================================================


class Suggestion(NamedTuple):
    tmdb_id: int
    title: str
    year: Optional[int]
    poster: Optional[str]
    vote_average: Optional[float]
    checked: bool
    tonight: Optional[WatchOption]
    via_vpn: Optional[WatchOption]


class Shelf(NamedTuple):
    title: str
    films: list[Suggestion]


def shelves(
    session: Session,
    *,
    profile: dict,
    member_ids: tuple[int, ...] = (),
    show: Show = "all",
    shuffle: int = 0,
) -> list[Shelf]:
    """
    The page's rows for the selected people.

    `shuffle` picks which films and people get a row, so a page can be reloaded
    unchanged or reshuffled. Rows take turns between people, so the largest
    history cannot crowd out the others.
    """
    # Not security: this only picks which rows to show.
    rng = random.Random(shuffle)  # nosec B311
    tastes = _tastes(session, member_ids)
    traits = _traits(session)
    titles = dict(session.query(DiscoverSeed.tmdb_id, DiscoverSeed.title).tuples().all())
    lists = {
        row.key: json.loads(row.tmdb_ids)
        for row in session.query(DiscoverList.key, DiscoverList.tmdb_ids)
    }
    films = {f.tmdb_id: f for f in session.query(DiscoverFilm).all()}
    skip_ids, skip_titles = _excluded(session, member_ids)

    analyzer = WatchStrategyAnalyzer(profile)
    countries = reachable_countries(profile)

    def offers(tmdb_id: int) -> list[OfferOut]:
        """
        One film's subscription offers, the only kind a card shows.

        Read per film: a page considers a few hundred, while the table holds
        every offer of every film ever checked.
        """
        rows = session.query(DiscoverOffer).filter(
            DiscoverOffer.tmdb_id == tmdb_id,
            DiscoverOffer.country_code.in_(countries),
            DiscoverOffer.monetization_type == "flatrate",
        )
        return [OfferOut.from_row(row) for row in rows]

    used: set[int] = set()  # A film appears in one row only.

    def view(tmdb_id: int) -> Optional[Suggestion]:
        film = films.get(tmdb_id)
        if film is None or tmdb_id in used or tmdb_id in skip_ids:
            return None
        if (fold(film.title), film.year) in skip_titles:
            return None
        if show != "all" and film.checked_at is None:
            return None
        strategy = analyzer.analyze_offers(offers(tmdb_id))
        via_vpn = strategy.vpn_options[0] if strategy.vpn_options else None
        if show == "tonight" and not strategy.best_option:
            return None
        if show == "reachable" and not (strategy.best_option or via_vpn):
            return None
        return Suggestion(
            tmdb_id,
            film.title,
            film.year,
            poster_url(film.poster_path),
            film.vote_average,
            film.checked_at is not None,
            strategy.best_option,
            via_vpn,
        )

    result: list[Shelf] = []

    def add(title: str, ids: list[int]) -> bool:
        row = []
        for tmdb_id in ids:
            suggestion = view(tmdb_id)
            if suggestion:
                row.append(suggestion)
                used.add(tmdb_id)
            if len(row) == ROW_SIZE:
                break
        if row:
            result.append(Shelf(title, row))
        return bool(row)

    def fill(count: int, options: Callable[[Taste], list[tuple[str, str]]]) -> None:
        """Up to `count` rows of one kind, one person after another."""
        queues = []
        for taste in tastes:
            queue = options(taste)
            rng.shuffle(queue)
            queues.append((taste, queue))
        rng.shuffle(queues)

        made = 0
        while made < count and any(queue for _, queue in queues):
            for taste, queue in queues:
                while queue and made < count:
                    title, key = queue.pop()
                    if len(tastes) > 1:
                        title = f"{title} · {taste.name}"
                    if not any(s.title == title for s in result) and add(title, lists.get(key, [])):
                        made += 1
                        break

    def because(ids: list[int], wording: str) -> list[tuple[str, str]]:
        return [(wording.format(titles[i]), f"film:{i}") for i in ids if i in titles]

    def by_role(role: str) -> Callable[[Taste], list[tuple[str, str]]]:
        return lambda taste: [
            (ROLES[role].title.format(name), f"{role}:{ident}")
            for ident, name in _favourites(taste.liked, traits, role)
        ]

    fill(2, lambda t: because(t.liked, "Because you liked {}"))
    fill(ROLES["director"].rows, by_role("director"))

    # Films that many different liked films lead to.
    leads = Counter(
        i for seed in {s for t in tastes for s in t.liked} for i in lists.get(f"film:{seed}", [])
    )
    shared = sorted((i for i, n in leads.items() if n >= 3), key=lambda i: (-leads[i], i))
    add("Several of your films lead here", shared)

    fill(ROLES["actor"].rows, by_role("actor"))
    fill(1, lambda t: because(t.wanted, "Because {} is on your watchlist"))
    for role in ("theme", "writer", "composer", "camera"):
        fill(ROLES[role].rows, by_role(role))
    fill(1, lambda t: because(t.liked, "Because you liked {}"))

    return result
