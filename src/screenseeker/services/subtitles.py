"""
Which films have the household's subtitles, and when to ask again.

TMDB leads: the nightly refresh says where films stream, and only a film that
became newly watchable on a subscription is looked up here. Films without the
subtitles are asked about again once in a while, because a service can add them
to a film it already has. Pages only ever read saved answers.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Callable, NamedTuple, Optional

from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from .. import settings
from ..database.models import Film, SubtitleCheck, SubtitleRequests
from ..enrichers.provider_names import provider_key
from ..enrichers.subtitle_client import SubtitleClient
from ..enrichers.watch_strategy import SubtitleStatus
from ..exceptions import SubtitleAPIError, SubtitleQuotaError
from ..logger import get_logger

logger = get_logger(__name__)

# Failures in a row after which the API is taken to be down for the night.
MAX_FAILURES_IN_A_ROW = 3


def place(country_code: str, provider_name: str) -> str:
    """One service in one country, as saved: "FR:netflix"."""
    return f"{country_code.upper()}:{provider_key(provider_name)}"


class WatchableFilm(NamedTuple):
    """A wanted film and everywhere the household's subscriptions show it."""

    film_id: int
    tmdb_id: int
    title: str
    places: set[str]


class FilmSubtitles:
    """The saved answer for one film, read for one language."""

    def __init__(self, check: Optional[SubtitleCheck], language: str):
        self._languages = json.loads(check.languages) if check else {}
        self._language = language

    def at(self, saved_place: str) -> SubtitleStatus:
        languages = self._languages.get(saved_place)
        if languages is None:
            return "unknown"
        return "yes" if self._language in languages else "no"

    def status(self, country_code: str, provider_name: str) -> SubtitleStatus:
        return self.at(place(country_code, provider_name))


def for_films(session: Session, film_ids: list[int], profile: dict) -> dict[int, FilmSubtitles]:
    """
    Saved subtitles by film id, including for films not checked yet.

    Empty when the household looks up none.
    """
    language = profile.get("subtitle_language")
    if not language or not film_ids:
        return {}
    rows = (
        session.query(Film.id, SubtitleCheck)
        .outerjoin(SubtitleCheck, SubtitleCheck.tmdb_id == Film.tmdb_id)
        .filter(Film.id.in_(film_ids))
    )
    return {film_id: FilmSubtitles(check, language) for film_id, check in rows}


def _checks(session: Session) -> dict[int, SubtitleCheck]:
    return {check.tmdb_id: check for check in session.query(SubtitleCheck)}


def films_with_subtitles(session: Session, films: list[WatchableFilm], language: str) -> set[int]:
    """Ids of the films that can be watched somewhere with the subtitles."""
    checks = _checks(session)
    return {
        film.film_id
        for film in films
        if film.tmdb_id in checks
        and any(
            FilmSubtitles(checks[film.tmdb_id], language).at(where) == "yes"
            for where in film.places
        )
    }


# ==============================================================================
# Asking the API
# ==============================================================================


def _is_settled(film: WatchableFilm, check: SubtitleCheck, language: str, base: str) -> bool:
    """
    Whether the film's label is green, so there is nothing to wait for.

    A film streaming at home is judged on that alone: Tonight ignores the VPN,
    and would go on saying "no subtitles" if a service at home added them.
    """
    at_home = {p for p in film.places if p.startswith(f"{base}:")}
    subtitles = FilmSubtitles(check, language)
    return any(subtitles.at(where) == "yes" for where in at_home or film.places)


def due(
    session: Session, films: list[WatchableFilm], *, language: str, base_country: str
) -> list[WatchableFilm]:
    """
    Films to ask about, most useful first.

    Never checked, then newly on another service, then still without the
    subtitles after a while. Films playable at home come first within each.
    """
    base = base_country.upper()
    cutoff = datetime.now(UTC) - timedelta(days=settings.SUBTITLE_RECHECK_DAYS)
    checks = _checks(session)
    queue: list[tuple[tuple, WatchableFilm]] = []

    for film in films:
        away = not any(p.startswith(f"{base}:") for p in film.places)
        check = checks.get(film.tmdb_id)
        if check is None:
            queue.append(((0, away, 0.0, film.film_id), film))
            continue

        checked_at = check.checked_at.replace(tzinfo=UTC)
        if film.places - set(json.loads(check.places)):
            queue.append(((1, away, checked_at.timestamp(), film.film_id), film))
        elif checked_at < cutoff and not _is_settled(film, check, language, base):
            queue.append(((2, away, checked_at.timestamp(), film.film_id), film))

    return [film for _, film in sorted(queue, key=lambda item: item[0])]


def _forget_places_left(session: Session, films: list[WatchableFilm]) -> None:
    """
    Drop places a film has since left, so that its return counts as new.

    A film no longer on any subscription has left them all.
    """
    now = {film.tmdb_id: film.places for film in films}
    for tmdb_id, check in _checks(session).items():
        before = set(json.loads(check.places))
        still_there = before & now.get(tmdb_id, set())
        if still_there != before:
            check.places = json.dumps(sorted(still_there))
    session.commit()


def _requests_left(session: Session, day: str) -> int:
    row = session.get(SubtitleRequests, day)
    return settings.SUBTITLE_REQUESTS_PER_DAY - (row.count if row else 0)


def _count_request(session: Session, day: str) -> None:
    """Record a request before making it, so a crash cannot hide one."""
    row = session.get(SubtitleRequests, day)
    if row is None:
        row = SubtitleRequests(day=day, count=0)
        session.add(row)
    row.count += 1
    session.commit()


def _save(session: Session, film: WatchableFilm, client: SubtitleClient) -> None:
    found = client.fetch(film.tmdb_id)
    check = session.get(SubtitleCheck, film.tmdb_id)
    if check is None:
        check = SubtitleCheck(tmdb_id=film.tmdb_id)
        session.add(check)
    check.languages = json.dumps(
        {
            f"{country}:{key}": sorted(langs) if langs else None
            for (country, key), langs in found.items()
        }
    )
    check.places = json.dumps(sorted(film.places))
    check.checked_at = datetime.now(UTC)
    session.commit()


class SubtitleReport(BaseModel):
    """What one run did."""

    model_config = ConfigDict(frozen=True)

    checked: int = 0
    waiting: int = 0  # Left for the next run, by the daily limit or a failure.
    errors: list[str] = []


def check_subtitles(
    session: Session,
    client: SubtitleClient,
    films: list[WatchableFilm],
    profile: dict,
    *,
    on_progress: Optional[Callable[[str], None]] = None,
) -> SubtitleReport:
    """
    Ask about the films that are due, within the daily limit.

    `films` is every watchable film, not a selection: comparing it with what was
    saved is how a film leaving or joining a service is noticed. A film that
    fails keeps its old answer and is due again on the next run.
    """
    _forget_places_left(session, films)
    queue = due(
        session,
        films,
        language=profile["subtitle_language"],
        base_country=profile["base_country"],
    )

    checked = 0
    failures = 0
    errors: list[str] = []
    for film in queue:
        day = datetime.now(UTC).date().isoformat()
        if _requests_left(session, day) <= 0 or failures == MAX_FAILURES_IN_A_ROW:
            break
        if on_progress:
            on_progress(film.title)

        _count_request(session, day)
        try:
            _save(session, film, client)
            checked += 1
            failures = 0
        except SubtitleQuotaError as exc:
            errors.append(str(exc))
            break
        except SubtitleAPIError as exc:
            logger.warning(f"Subtitles not read for '{film.title}': {exc}")
            errors.append(f"{film.title}: {exc}")
            failures += 1

    return SubtitleReport(checked=checked, waiting=len(queue) - checked, errors=errors)
