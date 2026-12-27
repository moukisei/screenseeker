import io
import zipfile

import pytest

from screenseeker.database.models import Member, WatchedFilm
from screenseeker.exceptions import ConfigurationError
from screenseeker.scrapers.letterboxd_history import Viewing, parse_export, parse_feed
from screenseeker.services import discover, history

PROFILE = {"base_country": "FR", "subscriptions": []}


def export(**files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name.replace("__", "/") + ".csv", text)
    return buffer.getvalue()


def member(session, name):
    row = Member(letterboxd_username=name, display_name=name, active=True)
    session.add(row)
    session.flush()
    return row


def test_export_merges_files_and_ignores_deleted_entries():
    data = export(
        watched="Date,Name,Year\n2024-01-01,Heat,1995\n",
        diary="Name,Year,Rating,Watched Date\nHeat,1995,3,2024-02-02\n",
        ratings="Name,Year,Rating\nHeat,1995,4.5\n",
        deleted__diary="Name,Year\nGone,2000\n",
    )

    assert parse_export(data) == [
        Viewing(title="Heat", year=1995, rating=4.5, watched_on="2024-02-02")
    ]


def test_a_file_that_is_not_an_export_is_refused():
    with pytest.raises(ConfigurationError):
        parse_export(b"not a zip")


def test_feed_keeps_films_and_skips_lists():
    feed = (
        "<rss><channel><item><letterboxd:filmTitle>Heat</letterboxd:filmTitle>"
        "<letterboxd:filmYear>1995</letterboxd:filmYear><tmdb:movieId>949</tmdb:movieId>"
        "<letterboxd:memberRating>4.0</letterboxd:memberRating></item>"
        "<item><title>A list</title></item></channel></rss>"
    )

    assert parse_feed(feed) == [Viewing(title="Heat", year=1995, tmdb_id=949, rating=4.0)]


def test_export_and_feed_describe_one_row(test_session):
    who = member(test_session, "a")
    history.record(test_session, who.id, [Viewing(title="Heat", year=1995)])
    added = history.record(test_session, who.id, [Viewing(title="Heat", year=1995, tmdb_id=949)])

    assert added == 0
    assert test_session.query(WatchedFilm).one().tmdb_id == 949


def movie(tmdb_id, votes=500, **extra):
    return {
        "id": tmdb_id,
        "title": f"C{tmdb_id}",
        "release_date": "2000-01-01",
        "vote_average": 7.0,
        "vote_count": votes,
        **extra,
    }


class FakeTMDB:
    """Every seed shares a director and recommends films 10, 11 and an obscure 12."""

    def find_movie_id(self, title, year):
        return 1

    def movie_bundle(self, tmdb_id):
        return {
            "title": f"Seed{tmdb_id}",
            "credits": {"crew": [{"id": 7, "name": "Mann", "job": "Director"}]},
            "recommendations": {"results": [movie(10), movie(11), movie(12, votes=3)]},
        }

    def person_credits(self, person_id):
        return {"crew": [movie(20, job="Director"), movie(21, job="Producer")]}

    def keyword_movies(self, keyword_id, min_votes):
        return []

    def enrich_by_id(self, tmdb_id):
        raise ConnectionError


def rows(session, **kwargs):
    return {
        shelf.title: [f.tmdb_id for f in shelf.films]
        for shelf in discover.shelves(session, profile=PROFILE, **kwargs)
    }


def test_rows_state_their_reason_and_drop_obscure_films(test_session):
    who = member(test_session, "a")
    history.record(
        test_session,
        who.id,
        [Viewing(title="A", tmdb_id=1, rating=3.0), Viewing(title="B", tmdb_id=2, rating=5.0)],
    )
    test_session.commit()

    report = discover.build(test_session, FakeTMDB())

    assert (report.films, report.lists, report.checked) == (2, 1, 0)
    assert report.failures
    found = rows(test_session)
    assert found["More from Mann"] == [20]
    assert sorted(i for t, ids in found.items() if t.startswith("Because") for i in ids) == [10, 11]


def test_disliked_films_start_no_row_and_seen_films_are_hidden(test_session):
    who = member(test_session, "a")
    history.record(test_session, who.id, [Viewing(title="Bad", tmdb_id=1, rating=2.0)])
    history.record(test_session, who.id, [Viewing(title="Fine", tmdb_id=2, rating=3.0)])
    history.record(test_session, who.id, [Viewing(title="C10", year=2000)])
    test_session.commit()

    discover.build(test_session, FakeTMDB())

    assert rows(test_session) == {"Because you liked Seed2": [11]}


def test_rows_take_turns_between_people(test_session):
    a, b = member(test_session, "a"), member(test_session, "b")
    history.record(
        test_session, a.id, [Viewing(title=f"A{i}", tmdb_id=i, rating=4) for i in (1, 2, 3)]
    )
    history.record(test_session, b.id, [Viewing(title="B", tmdb_id=4, rating=4)])
    test_session.commit()
    discover.build(test_session, FakeTMDB())

    assert any(title.endswith("· b") for title in rows(test_session))
