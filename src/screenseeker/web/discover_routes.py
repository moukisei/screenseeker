"""The Discover page: suggestions, "seen it", and the history upload."""

from datetime import date
from typing import Annotated, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from starlette.responses import HTMLResponse, RedirectResponse, Response

from ..database.models import DiscoverFilm, DiscoverHidden
from ..exceptions import ConfigurationError
from ..scrapers.letterboxd_history import parse_export
from ..services import discover, history, jobs
from ..services import members as member_service
from .deps import require_user
from .rendering import render
from .routes import DbSession, Profile, _member_ids

router = APIRouter()

MAX_UPLOAD_BYTES = 10 * 1024 * 1024


def _url(members: tuple[int, ...], show: str, shuffle: int) -> str:
    params: dict = {"show": show, "shuffle": shuffle}
    if members:
        params["members"] = ",".join(str(m) for m in members)
    return f"/discover?{urlencode(params)}"


@router.get("/discover", response_class=HTMLResponse)
def discover_view(
    request: Request,
    db: DbSession,
    profile: Profile,
    members: Annotated[Optional[list[str]], Query()] = None,
    show: discover.Show = "all",
    shuffle: Optional[int] = None,
    imported: Optional[int] = None,
    error: Optional[str] = None,
) -> HTMLResponse:
    """Films nobody has listed, in rows chosen for whoever is selected."""
    selected = _member_ids(members)
    # New rows each day unless the URL asks for particular ones.
    shuffle = date.today().toordinal() if shuffle is None else shuffle
    return render(
        request,
        "discover.html",
        {
            "shelves": discover.shelves(
                db, profile=profile, member_ids=selected, show=show, shuffle=shuffle
            ),
            "household": member_service.list_members(db),
            "history_counts": history.counts(db),
            "selected": selected,
            "show": show,
            "shuffle": shuffle,
            "shuffle_url": _url(selected, show, shuffle + 1),
            "latest_job": jobs.latest(db, kind="discover"),
            "imported": imported,
            "error": error,
        },
    )


@router.post("/discover/seen", dependencies=[Depends(require_user)])
def mark_seen(
    db: DbSession,
    tmdb_id: Annotated[int, Form()],
    members: Annotated[str, Form()] = "",
    show: Annotated[discover.Show, Form()] = "all",
    shuffle: Annotated[int, Form()] = 0,
) -> Response:
    """Stop suggesting a film to whoever is selected."""
    if db.get(DiscoverFilm, tmdb_id) is None:
        raise HTTPException(status_code=404, detail="No such suggestion.")

    selected = _member_ids([members])
    for member in member_service.list_members(db):
        if not selected or member.id in selected:
            db.merge(DiscoverHidden(member_id=member.id, tmdb_id=tmdb_id))
    db.commit()
    return RedirectResponse(url=_url(selected, show, shuffle), status_code=303)


@router.post("/discover/import", dependencies=[Depends(require_user)])
def import_history(
    db: DbSession,
    member_id: Annotated[int, Form()],
    export: Annotated[UploadFile, File()],
) -> Response:
    """Load one member's Letterboxd export."""
    if member_service.get_member(db, member_id) is None:
        raise HTTPException(status_code=404, detail="No such member.")

    try:
        data = export.file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise ConfigurationError("That file is too large to be a Letterboxd export.")
        viewings = parse_export(data)
    except ConfigurationError as bad:
        return RedirectResponse(url=f"/discover?{urlencode({'error': str(bad)})}", status_code=303)

    history.record(db, member_id, viewings)
    db.commit()
    return RedirectResponse(url=f"/discover?imported={len(viewings)}", status_code=303)
