"""
TMDB enrichment: fetching availability and writing it down.

Both halves live here. They used to sit in database/service.py and
database/queries.py, one level below this package and doing the same job -
`database.service` next to `services.*` was a name collision waiting to be
imported wrongly.

Progress is reported through a callback rather than written to a terminal, so
the same code drives the CLI progress bar and the background job runner.
"""

from datetime import UTC, datetime, timedelta
from typing import Callable, Optional

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_
from sqlalchemy.orm import Session

from ..database.models import Film, StreamingOffer
from ..enrichers.enrichment_models import EnrichmentResult, TMDBMovieInfo
from ..enrichers.matching import (
    GOOD_MATCHES,
    MANUAL_MATCH,
    SETTLED_MATCHES,
    confidence,
)
from ..enrichers.tmdb_enricher import TMDBEnricher
from ..exceptions import ConfigurationError, TMDBNotFoundError
from ..logger import get_logger
from ..user_config import get_tmdb_api_key
from .library import IS_WANTED, merge_films, offer_counts
from .models import FilmSummary

logger = get_logger(__name__)

# Called with (completed, total, current_film_title).
ProgressCallback = Callable[[int, int, str], None]


class FilmError(BaseModel):
    """One film that failed to enrich."""

    model_config = ConfigDict(frozen=True)

    film_id: Optional[int] = None
    title: str
    error: str


class EnrichmentReport(BaseModel):
    """Outcome of a batch run."""

    model_config = ConfigDict(frozen=True)

    total: int = Field(..., description="Films attempted")
    succeeded: int = 0
    failed: int = 0
    errors: list[FilmError] = Field(default_factory=list)

    @property
    def all_succeeded(self) -> bool:
        return self.failed == 0


def build_enricher(cfg: dict) -> TMDBEnricher:
    """
    Construct a TMDB client from the user's config.

    Lives here rather than in the CLI because the background runner needs the
    same object, and a second copy of this would be a second place for the key
    lookup to drift.
    """
    api_key = get_tmdb_api_key(cfg)
    if not api_key:
        raise ConfigurationError(
            "TMDB API key not configured. Run `screenseeker config init`, or set TMDB_API_KEY."
        )

    tmdb = cfg.get("tmdb", {})
    return TMDBEnricher(
        api_key=api_key,
        rate_limit_per_second=tmdb.get("rate_limit", 5.0),
        language=tmdb.get("language", "en-US"),
    )


def stale_films(session: Session, days: int = 7) -> list[Film]:
    """
    Film rows never checked, or checked longer than `days` ago.

    Restricted to films someone still has on their watchlist. A film the
    household has dropped is not shown anywhere, so fetching its availability
    spends the TMDB rate limit on an answer nobody will ever read - and the
    nightly refresh would keep paying for it forever.
    """
    cutoff = datetime.now(UTC) - timedelta(days=days)
    return (
        session.query(Film)
        .filter(or_(Film.last_checked.is_(None), Film.last_checked < cutoff), IS_WANTED)
        .all()
    )


def select_stale(
    session: Session, days: int = 7, limit: Optional[int] = None
) -> tuple[list[FilmSummary], int]:
    """
    Films that need a TMDB fetch.

    This covers both films never checked and films whose data has aged past
    `days` - a never-checked film is stale, which is why there is no separate
    "unenriched" selection.

    Returns (selection, total_found) so callers can say "doing N of M".
    """
    films = stale_films(session, days=days)
    total = len(films)
    if limit:
        films = films[:limit]
    counts = offer_counts(session, [f.id for f in films])
    return [FilmSummary.from_film(f, offer_count=counts.get(f.id, 0)) for f in films], total


def enrich_films(
    session: Session,
    enricher: TMDBEnricher,
    films: list[FilmSummary],
    *,
    on_progress: Optional[ProgressCallback] = None,
) -> EnrichmentReport:
    """
    Enrich each film in turn, collecting rather than raising per-film errors.

    One film failing must not abort the batch - a single bad TMDB response
    should not cost the caller the whole run.
    """
    total = len(films)
    succeeded = 0
    errors: list[FilmError] = []

    for index, film in enumerate(films, start=1):
        if on_progress:
            on_progress(index, total, film.full_title)

        try:
            row = session.get(Film, film.id)
            # Gone when an earlier film in this run turned out to be the same one.
            if row is not None:
                refresh_film(session, enricher, row)
            succeeded += 1
        except Exception as exc:  # noqa: BLE001 - recorded, not swallowed
            logger.warning(f"Enrichment failed for '{film.full_title}': {exc}")
            errors.append(FilmError(film_id=film.id, title=film.full_title, error=str(exc)))

    return EnrichmentReport(
        total=total,
        succeeded=succeeded,
        failed=len(errors),
        errors=errors,
    )


# ==============================================================================
# Persistence
#
# Fetching one film and writing the result down. Moved here from
# database/service.py: it was a second service layer under this one.
# ==============================================================================


def _offer_to_row(offer) -> dict:
    """
    Map a Pydantic StreamingOffer to a `streaming_offers` row dict.

    The Pydantic model calls the field `offer_type`; the column is
    `monetization_type`. This function is the only place that translation
    happens - do not inline it at call sites.
    """
    return {
        "country_code": offer.country_code,
        "country_name": offer.country_name,
        "provider_id": offer.provider_id,
        "provider_name": offer.provider_name,
        "monetization_type": offer.offer_type,
        "streaming_url": offer.streaming_url,
        "logo_path": offer.logo_path,
        "display_priority": offer.display_priority,
    }


def _apply_tmdb_fields(film: Film, tmdb_movie) -> None:
    """
    Copy TMDB movie data onto a Film row.

    Shared by the create and update paths so a newly added TMDB field cannot
    be persisted on one path and silently dropped on the other.
    """
    film.tmdb_id = tmdb_movie.tmdb_id
    film.tmdb_title = tmdb_movie.title
    film.tmdb_year = tmdb_movie.year
    film.tmdb_release_date = tmdb_movie.release_date
    film.poster_path = tmdb_movie.poster_path
    film.overview = tmdb_movie.overview
    film.vote_average = tmdb_movie.vote_average
    film.vote_count = tmdb_movie.vote_count
    film.runtime = tmdb_movie.runtime


def save_streaming_offers(
    session: Session,
    film_id: int,
    offers: list[dict],
    checked_at: Optional[datetime] = None,
) -> int:
    """Replace a film's offers wholesale. TMDB gives the full picture each time."""
    session.query(StreamingOffer).filter(StreamingOffer.film_id == film_id).delete()

    checked_at = checked_at or datetime.now(UTC)
    for offer_data in offers:
        session.add(StreamingOffer(film_id=film_id, checked_at=checked_at, **offer_data))

    session.flush()
    logger.debug(f"Saved {len(offers)} streaming offers for film ID {film_id}")

    return len(offers)


def _forget_match(session: Session, film: Film) -> Film:
    """Drop everything that came from TMDB, offers included. Nothing fitted."""
    film.tmdb_id = None
    film.tmdb_title = None
    film.tmdb_year = None
    film.tmdb_release_date = None
    film.poster_path = None
    film.overview = None
    film.vote_average = None
    film.vote_count = None
    film.runtime = None
    film.year_mismatch = False
    film.match_confidence = "none"
    film.last_checked = datetime.now(UTC)
    session.flush()
    save_streaming_offers(session, film.id, [])
    return film


def _is_the_film(film: Film, tmdb_movie: TMDBMovieInfo) -> bool:
    """Whether a row's own title and year agree that it is this TMDB film."""
    if film.match_confidence == MANUAL_MATCH and film.tmdb_id == tmdb_movie.tmdb_id:
        return True
    titles = [tmdb_movie.title, tmdb_movie.original_title or ""]
    level = confidence(film.letterboxd_title, film.letterboxd_year, titles, tmdb_movie.year)
    return level in GOOD_MATCHES


def update_film_from_enrichment(session: Session, film: Film, enrichment: EnrichmentResult) -> Film:
    """Refresh an existing film's TMDB fields and replace its offers."""
    tmdb_movie = enrichment.tmdb_movie

    # tmdb_id is unique. Writing one that another row already holds would fail
    # the constraint mid-batch, so the collision is resolved before the write.
    #
    # Two rows resolving to one TMDB id means two members' watchlists spelled
    # the same film differently - a missing year, different punctuation - so
    # they are merged rather than flagged. Flagging was the old answer, and it
    # left the losing row permanently without offers, showing in the grid as
    # "nowhere to stream" while its twin streamed fine.
    #
    # Merging deletes a row, so it takes two rows that are sure. One that holds
    # the id by mistake lets go of it, and a guess does not swallow a film.
    if film.tmdb_id != tmdb_movie.tmdb_id:
        clash = session.query(Film).filter(Film.tmdb_id == tmdb_movie.tmdb_id).first()
        if clash and clash.id != film.id and not _is_the_film(clash, tmdb_movie):
            logger.info(f"'{clash.full_title}' was wrongly matched to {tmdb_movie.tmdb_id}")
            _forget_match(session, clash)
            clash.last_checked = None
            session.flush()
        elif clash and clash.id != film.id and enrichment.match_confidence not in SETTLED_MATCHES:
            return _forget_match(session, film)
        elif clash and clash.id != film.id:
            logger.info(
                f"'{film.full_title}' (ID: {film.id}) is the same film as "
                f"'{clash.full_title}' (ID: {clash.id}) - TMDB ID {tmdb_movie.tmdb_id}. Merging."
            )
            # The enriched row survives: it already holds the TMDB id, the
            # poster and the offers, so keeping it means nothing is refetched.
            merge_films(session, keep=clash, drop=film)
            film = clash

    # Checked after the merge, which can hand us a row somebody corrected.
    chosen = film.match_confidence == MANUAL_MATCH and film.tmdb_id == tmdb_movie.tmdb_id

    _apply_tmdb_fields(film, tmdb_movie)
    film.match_confidence = MANUAL_MATCH if chosen else enrichment.match_confidence
    film.last_checked = datetime.now(UTC)

    if film.letterboxd_year and tmdb_movie.year:
        film.year_mismatch = film.letterboxd_year != tmdb_movie.year

    session.flush()

    # Even when there are none: a film that left every service has to lose its
    # old offers, or it goes on showing as available.
    save_streaming_offers(session, film.id, [_offer_to_row(o) for o in enrichment.streaming_offers])

    logger.info(f"Updated streaming offers for '{film.full_title}'")
    return film


def search_tmdb_candidates(enricher: TMDBEnricher, title: str, year: Optional[int] = None):
    """Thin pass-through so routes call into `services`, never an enricher directly."""
    return enricher.search_candidates(title, year)


def rematch_film(session: Session, enricher: TMDBEnricher, film: Film, tmdb_id: int) -> Film:
    """
    Point an existing film at a different TMDB id and refresh it from there.

    For when TMDB's automatic match picked the wrong film: `enrich_by_id`
    skips search entirely (a person already found the right one), and this
    reuses `update_film_from_enrichment` so a manually-corrected match is
    written down through the exact same path as a normal refresh - no second
    place for a future field to be persisted on one path and not the other.

    The film is marked as matched by hand, which is what makes later refreshes
    come back here with the same id instead of searching.
    """
    enrichment = enricher.enrich_by_id(tmdb_id)
    if not enrichment.success or not enrichment.tmdb_movie:
        raise TMDBNotFoundError(title=f"TMDB id {tmdb_id}")

    film = update_film_from_enrichment(session, film, enrichment)
    film.match_confidence = MANUAL_MATCH
    session.flush()
    return film


def rematch_film_by_id(
    session: Session, enricher: TMDBEnricher, film_id: int, tmdb_id: int
) -> Optional[Film]:
    """
    `rematch_film`, looked up by film id.

    The web layer stays ORM-free - this is the one place a film id turns into
    a `Film` row for the correction flow, so the route only ever holds the
    result. Returns None when the film does not exist, for the route to turn
    into a 404.
    """
    film = session.get(Film, film_id)
    if film is None:
        return None
    return rematch_film(session, enricher, film, tmdb_id)


def refresh_film(session: Session, enricher: TMDBEnricher, film: Film) -> Film:
    """
    Fetch one film from TMDB and write the result down.

    A settled match is looked up by id. Searching again could only replace it
    with something worse, which is how a correct film once turned into another
    overnight. Without a year the title alone decided, so that is not settled.
    """
    settled = film.match_confidence == MANUAL_MATCH or (
        film.match_confidence in GOOD_MATCHES and film.letterboxd_year is not None
    )
    if film.tmdb_id and settled:
        result = enricher.enrich_by_id(film.tmdb_id)
        if result.success:
            kept = result.model_copy(update={"match_confidence": film.match_confidence})
            return update_film_from_enrichment(session, film, kept)
        if film.match_confidence == MANUAL_MATCH:
            raise TMDBNotFoundError(title=film.full_title)
        # TMDB dropped the entry, usually as a duplicate. Look for the other.

    result = enricher.enrich(film.letterboxd_title, film.letterboxd_year)
    if not result.success or not result.tmdb_movie:
        return _forget_match(session, film)
    return update_film_from_enrichment(session, film, result)
