"""Recording what each member has seen."""

from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..database.models import WatchedFilm
from ..logger import get_logger
from ..scrapers import letterboxd_history
from ..scrapers.letterboxd_history import Viewing

logger = get_logger(__name__)


def record(session: Session, member_id: int, viewings: list[Viewing]) -> int:
    """
    Merge viewings into a member's history. Returns how many films were new.

    A film is matched by TMDB id, then by title and year, so the export and the
    feed describe one row between them.
    """
    rows = session.query(WatchedFilm).filter(WatchedFilm.member_id == member_id).all()
    by_id = {r.tmdb_id: r for r in rows if r.tmdb_id}
    by_title = {(r.title.casefold(), r.year): r for r in rows}

    added = 0
    for viewing in viewings:
        key = (viewing.title.casefold(), viewing.year)
        row: Optional[WatchedFilm] = by_id.get(viewing.tmdb_id) or by_title.get(key)
        if row is None:
            row = WatchedFilm(member_id=member_id, title=viewing.title, year=viewing.year)
            session.add(row)
            added += 1

        if viewing.tmdb_id:
            row.tmdb_id = viewing.tmdb_id
            by_id[viewing.tmdb_id] = row
        if viewing.rating is not None:
            row.rating = viewing.rating
        if viewing.watched_on:
            row.watched_on = max(viewing.watched_on, row.watched_on or "")
        by_title[key] = row

    session.flush()
    return added


def sync_feed(session: Session, member_id: int, username: str) -> int:
    """Read a member's feed into their history. Raises if it cannot be fetched."""
    text = letterboxd_history.fetch_feed(username)
    return record(session, member_id, letterboxd_history.parse_feed(text))


def counts(session: Session) -> dict[int, int]:
    """Films of history per member id."""
    rows = (
        session.query(WatchedFilm.member_id, func.count(WatchedFilm.id))
        .group_by(WatchedFilm.member_id)
        .all()
    )
    return {row[0]: row[1] for row in rows}
