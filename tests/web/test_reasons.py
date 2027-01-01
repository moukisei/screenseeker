from datetime import UTC, datetime

from screenseeker.database.models import FilmFact
from tests.web.conftest import make_film


def prize(db, tmdb_id):
    db.add(FilmFact(source="won", tmdb_id=tmdb_id, prize="Q102427", fetched_at=datetime.now(UTC)))
    db.commit()


def test_tonight_shows_the_reason_and_keeps_its_line_without_one(client, db):
    netflix = [("FR", "Netflix", "flatrate")]
    make_film(db, "Burning", 2018, tmdb_id=1, offers=netflix)
    make_film(db, "Plain", 2000, tmdb_id=2, offers=netflix)
    db.commit()
    prize(db, 1)

    page = client.get("/tonight").text

    assert '<p class="card__reason">One of Barack Obama’s favourite films of 2018</p>' in page
    assert '<p class="card__reason"></p>' in page
    assert page.count('<template class="card__why">') == 1
    assert "Won the Oscar for Best Picture" in page  # The second, for "Pick for me".


def test_the_films_page_shows_the_reasons_and_nothing_when_there_are_none(client, db):
    known = make_film(db, "Known", tmdb_id=1)
    plain = make_film(db, "Plain", tmdb_id=2)
    db.commit()
    prize(db, 1)

    assert "Won the Oscar for Best Picture" in client.get(f"/film/{known.id}").text
    assert "Reasons to watch it" not in client.get(f"/film/{plain.id}").text


def test_the_library_stays_as_it_was(client, db):
    make_film(db, "Burning", 2018, tmdb_id=1)
    db.commit()
    page = client.get("/").text
    assert "Burning" in page
    assert "card__reason" not in page
