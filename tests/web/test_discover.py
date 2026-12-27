from screenseeker.database.models import DiscoverHidden, WatchedFilm
from screenseeker.scrapers.letterboxd_history import Viewing
from screenseeker.services import discover, history
from tests.services.test_discover import FakeTMDB, export, member


def test_page_shows_rows_and_seen_it_hides_a_film(client, db):
    who = member(db, "a")
    history.record(db, who.id, [Viewing(title="Liked", tmdb_id=1, rating=4.0)])
    db.commit()
    discover.build(db, FakeTMDB())

    page = client.get("/discover").text
    assert "Because you liked Seed1" in page and "C10" in page

    client.post("/discover/seen", data={"tmdb_id": 10})

    assert "C10" not in client.get("/discover").text
    assert db.query(DiscoverHidden).count() == 1
    assert db.query(WatchedFilm).count() == 1


def test_uploading_an_export_records_history(client, db):
    who = member(db, "a")
    db.commit()
    data = export(watched="Name,Year\nHeat,1995\n")

    response = client.post(
        "/discover/import", data={"member_id": who.id}, files={"export": ("x.zip", data)}
    )

    assert "Imported 1 film(s)" in response.text
    assert db.query(WatchedFilm).one().title == "Heat"


def test_a_bad_upload_comes_back_as_a_message(client, db):
    who = member(db, "a")
    db.commit()

    response = client.post(
        "/discover/import", data={"member_id": who.id}, files={"export": ("x.zip", b"nope")}
    )

    assert "not a ZIP archive" in response.text
