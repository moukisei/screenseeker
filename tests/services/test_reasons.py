import json
from datetime import UTC, datetime, timedelta

import pytest

from screenseeker.database.models import DiscoverSeed, Film, FilmFact, WatchedFilm
from screenseeker.enrichers.acclaim import Fact, film_key
from screenseeker.exceptions import AcclaimError
from screenseeker.services import reasons
from tests.services.test_discover import member

PICTURE, DIRECTOR, PALME = "Q102427", "Q103360", "Q179808"


@pytest.fixture
def household(test_session):
    return member(test_session, "Ana")


def seed(session, tmdb_id, directors=(), actors=()):
    traits = {"director": [[0, n] for n in directors], "actor": [[0, n] for n in actors]}
    session.add(
        DiscoverSeed(
            tmdb_id=tmdb_id, title="", traits=json.dumps(traits), fetched_at=datetime.now(UTC)
        )
    )


def listed(session, title="Raging Bull", year=1980, tmdb_id=1, confidence="exact", **people):
    film = Film(
        letterboxd_title=title,
        letterboxd_year=year,
        tmdb_id=tmdb_id,
        match_confidence=confidence,
        date_added=datetime.now(UTC),
    )
    session.add(film)
    session.flush()
    seed(session, tmdb_id, **(people or {"directors": ["Martin Scorsese"]}))
    return film


def rated(session, who, title, rating, tmdb_id, **people):
    session.add(WatchedFilm(member_id=who.id, title=title, tmdb_id=tmdb_id, rating=rating))
    seed(session, tmdb_id, **people)


def fact(session, source, **fields):
    session.add(FilmFact(source=source, fetched_at=datetime(2026, 1, 1), **fields))


def ballot(session, who, title="Raging Bull", year=1980, directors="Martin Scorsese"):
    key = film_key(title)
    fact(session, "ballots", title_key=key, year=year, directors=directors, who=who)


def texts(session, film):
    session.flush()
    return [reason.text for reason in reasons.for_films(session, [film.id]).get(film.id, [])]


def test_a_film_nothing_is_known_about_has_no_reason(test_session, household):
    assert texts(test_session, listed(test_session)) == []


def test_a_liked_directors_favourite_names_the_film_that_explains_it(test_session, household):
    film = listed(test_session)
    rated(test_session, household, "Mother", 4.5, 2, directors=["Bong Joon Ho"])
    rated(test_session, household, "Moonlight", 4, 3, directors=["Barry Jenkins"])
    for name in ("Barry Jenkins", "Bong Joon-ho", "Somebody Unknown"):
        ballot(test_session, name)
    test_session.flush()

    assert reasons.for_films(test_session, [film.id])[film.id] == [
        reasons.Reason(
            "One of Bong Joon Ho’s ten favourite films",
            "Director of Mother, which you gave 4.5. Also chosen by Barry Jenkins",
        )
    ]


def test_with_two_people_the_reason_says_who_gave_the_rating(test_session, household):
    member(test_session, "Ben")
    film = listed(test_session)
    rated(test_session, household, "GoodFellas", 5, 2, directors=["Martin Scorsese"])
    test_session.flush()

    (reason,) = reasons.for_films(test_session, [film.id])[film.id]
    assert reason == ("Directed by Martin Scorsese", "Director of GoodFellas, which Ana gave 5")


def test_two_reasons_at_most_and_never_two_prizes(test_session, household):
    film = listed(test_session)
    rated(test_session, household, "GoodFellas", 5, 2, directors=["Martin Scorsese"])
    for prize in (DIRECTOR, PALME):
        fact(test_session, "won", tmdb_id=1, prize=prize)
    assert texts(test_session, film) == [
        "Won the Palme d’Or in Cannes",
        "Directed by Martin Scorsese",
    ]

    for number in range(5):
        ballot(test_session, f"Director {number}")
    assert texts(test_session, film) == [
        "In the ten favourites of 5 directors",
        "Won the Palme d’Or in Cannes",
    ]


def test_a_prize_won_beats_a_bigger_nomination(test_session, household):
    film = listed(test_session)
    fact(test_session, "nominated", tmdb_id=1, prize=PICTURE)
    assert texts(test_session, film) == ["Nominated for the Oscar for Best Picture"]
    fact(test_session, "won", tmdb_id=1, prize=DIRECTOR)
    assert texts(test_session, film) == ["Won the Oscar for Best Director"]


def test_a_rating_below_four_or_of_the_film_itself_vouches_for_nobody(test_session, household):
    film = listed(test_session)
    rated(test_session, household, "Hugo", 3.5, 2, directors=["Martin Scorsese"])
    test_session.add(WatchedFilm(member_id=household.id, title="Raging Bull", tmdb_id=1, rating=5))
    assert texts(test_session, film) == []


def test_a_namesake_does_not_lend_its_reasons(test_session, household):
    film = listed(test_session, "Heat", 1995, directors=["Michael Mann"])
    rated(test_session, household, "Mother", 4.5, 2, directors=["Bong Joon Ho"])
    ballot(test_session, "Bong Joon-ho", "Heat", 1995, "Somebody Else")
    ballot(test_session, "Bong Joon-ho", "Heat", 1972, "Paul Morrissey")
    assert texts(test_session, film) == []


def test_directors_do_not_recommend_their_own_film(test_session, household):
    film = listed(test_session)
    rated(test_session, household, "GoodFellas", 5, 2, directors=["Martin Scorsese"])
    ballot(test_session, "Martin Scorsese")
    assert texts(test_session, film) == ["Directed by Martin Scorsese"]


def test_an_actors_closet_pick_counts_but_a_shared_name_does_not(test_session, household):
    film = listed(test_session)
    for number in (2, 3):
        cast = ["Steve McQueen", "Koji Yakusho"]
        rated(test_session, household, f"Film {number}", 5, number, actors=cast)
    pick = {"title_key": "ragingbull", "year": 1980, "directors": "Martin Scorsese"}
    fact(test_session, "closet", who="Steve McQueen", **pick)
    assert texts(test_session, film) == []
    fact(test_session, "closet", who="Koji Yakusho", **pick)
    assert texts(test_session, film) == ["Picked by Koji Yakusho in the Criterion Closet"]


def test_an_actor_needs_two_films_we_loved_whatever_the_role(test_session, household):
    cast = ["Somebody New", "Jeremy Renner", "Brad Pitt"]
    film = listed(test_session, directors=["Martin Scorsese"], actors=cast)
    rated(test_session, household, "Se7en", 4.5, 2, actors=["Brad Pitt", "Jeremy Renner"])
    assert texts(test_session, film) == []

    rated(test_session, household, "Snatch", 4, 3, actors=["Brad Pitt"])
    test_session.flush()
    assert reasons.for_films(test_session, [film.id])[film.id] == [
        reasons.Reason("With Brad Pitt", "You gave 4.5 to Se7en and 4 to Snatch")
    ]


def test_one_film_rated_by_two_people_is_still_one_film(test_session, household):
    ben = member(test_session, "Ben")
    film = listed(test_session, directors=["Martin Scorsese"], actors=["Brad Pitt"])
    rated(test_session, household, "Se7en", 4.5, 2, actors=["Brad Pitt"])
    test_session.add(WatchedFilm(member_id=ben.id, title="Se7en", tmdb_id=2, rating=5))
    assert texts(test_session, film) == []

    rated(test_session, household, "Snatch", 4, 3, actors=["Brad Pitt"])
    test_session.flush()
    (reason,) = reasons.for_films(test_session, [film.id])[film.id]
    assert reason.detail == "Ben gave 5 to Se7en and Ana gave 4 to Snatch"


def test_a_prize_comes_before_an_actor(test_session, household):
    film = listed(test_session, directors=["Martin Scorsese"], actors=["Brad Pitt"])
    for number in (2, 3):
        rated(test_session, household, f"Film {number}", 5, number, actors=["Brad Pitt"])
    fact(test_session, "nominated", tmdb_id=1, prize=PICTURE)
    assert texts(test_session, film) == [
        "Nominated for the Oscar for Best Picture",
        "With Brad Pitt",
    ]


@pytest.mark.parametrize(
    "title, year, expected",
    [
        ("Burning", 2018, ["One of Barack Obama’s favourite films of 2018"]),
        ("Drive My Car", 2021, ["One of Barack Obama’s favourite films of 2021"]),
        ("Summer of Soul (...or, When the Revolution Could Not Be Televised)", 2021, None),
        ("Monster", 2003, []),
    ],
)
def test_obamas_yearly_list(test_session, household, title, year, expected):
    film = listed(test_session, title, year)
    if expected is None:
        expected = ["One of Barack Obama’s favourite films of 2021"]
    assert texts(test_session, film) == expected


def test_a_doubtful_match_has_no_reason(test_session, household):
    film = listed(test_session, "Burning", 2018, confidence="medium")
    fact(test_session, "won", tmdb_id=1, prize=PALME)
    assert texts(test_session, film) == []


def test_critics_come_after_prizes_and_before_actors(test_session, household):
    film = listed(test_session, directors=["Martin Scorsese"], actors=["Brad Pitt"])
    for number in (2, 3):
        rated(test_session, household, f"Film {number}", 5, number, actors=["Brad Pitt"])
    line = {"title_key": "ragingbull", "directors": "Martin Scorsese"}
    fact(test_session, "cahiers", year=1981, place=8, **line)
    assert texts(test_session, film) == [
        "Number 8 in Cahiers du Cinéma’s top 10 of 1981",
        "With Brad Pitt",
    ]
    fact(test_session, "best_of_year", year=1981, place=2, **line)
    assert texts(test_session, film)[0] == "Among critics’ best films of 1981"
    fact(test_session, "greatest", year=1980, place=40, **line)
    assert texts(test_session, film)[0] == "Among the 100 greatest films of all time"
    fact(test_session, "won", tmdb_id=1, prize=DIRECTOR)
    assert texts(test_session, film) == [
        "Won the Oscar for Best Director",
        "Among the 100 greatest films of all time",
    ]


@pytest.mark.parametrize(
    "rating, votes, expected",
    [(8.44, 32100, ["Rated 8.4 by 32,100 viewers"]), (10, 3, []), (7.9, 9000, []), (9, None, [])],
)
def test_viewers_count_when_there_are_enough_of_them(
    test_session, household, rating, votes, expected
):
    film = listed(test_session)
    film.vote_average, film.vote_count = rating, votes
    assert texts(test_session, film) == expected


def test_the_audience_prize_is_not_one_of_the_big_prizes(test_session, household):
    film = listed(test_session)
    fact(test_session, "won", tmdb_id=1, prize="Q39087364")
    assert texts(test_session, film) == ["Won the audience prize in Toronto"]


def test_directors_then_viewers_then_actors_follow_the_critics(test_session, household):
    film = listed(test_session, directors=["Martin Scorsese"], actors=["Brad Pitt"])
    film.vote_average, film.vote_count = 8.2, 5000
    for number in (2, 3):
        rated(test_session, household, f"Film {number}", 5, number, actors=["Brad Pitt"])
    assert texts(test_session, film) == ["Rated 8.2 by 5,000 viewers", "With Brad Pitt"]

    rated(test_session, household, "GoodFellas", 5, 4, directors=["Martin Scorsese"])
    assert texts(test_session, film) == [
        "Directed by Martin Scorsese",
        "Rated 8.2 by 5,000 viewers",
    ]
    fact(test_session, "cahiers", title_key="ragingbull", year=1981, directors="Scorsese", place=8)
    assert texts(test_session, film) == [
        "Number 8 in Cahiers du Cinéma’s top 10 of 1981",
        "Directed by Martin Scorsese",
    ]


class TestRefresh:
    @pytest.fixture
    def sources(self, monkeypatch):
        found = {name: lambda: [Fact(tmdb_id=7, prize=PALME)] for name in reasons.SOURCES}
        monkeypatch.setattr(reasons, "SOURCES", found)
        return found

    def count(self, session, source):
        return session.query(FilmFact).filter(FilmFact.source == source).count()

    def test_lists_are_replaced_once_a_week_old(self, test_session, sources):
        assert reasons.refresh(test_session) == []
        assert self.count(test_session, "won") == 1

        sources["won"] = lambda: [Fact(tmdb_id=i, prize=PALME) for i in range(3)]
        reasons.refresh(test_session)
        assert self.count(test_session, "won") == 1

        week_ago = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
        test_session.query(FilmFact).update({"fetched_at": week_ago})
        reasons.refresh(test_session)
        assert self.count(test_session, "won") == 3

    @pytest.mark.parametrize("broken", ["down", "empty", "short"])
    def test_a_broken_source_keeps_the_last_copy(self, test_session, sources, broken):
        def down():
            raise AcclaimError("The list answered 503")

        for i in range(10):
            fact(test_session, "won", tmdb_id=i, prize=PALME)
        test_session.commit()
        short = [Fact(tmdb_id=1, prize=PALME)] * 4
        sources["won"] = {"down": down, "empty": lambda: [], "short": lambda: short}[broken]

        (failure,) = reasons.refresh(test_session)

        assert "won" in failure
        assert self.count(test_session, "won") == 10
        assert self.count(test_session, "closet") == 1
