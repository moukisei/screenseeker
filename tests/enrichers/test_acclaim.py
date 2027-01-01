"""Reading the lists of favourites and prizes, without ever downloading them."""

import json

import pytest
import requests

from screenseeker.enrichers import acclaim
from screenseeker.enrichers.acclaim import Fact, person_key
from screenseeker.exceptions import AcclaimError


def test_only_directors_ballots_are_read():
    text = json.dumps(
        {
            "films": [
                {"t": "Mulholland Dr.", "y": "2001", "d": "David Lynch"},
                {"t": "Vertigo", "y": "1958", "d": "Alfred Hitchcock"},
            ],
            "voters": [
                {"n": "A Director", "ty": "d", "f": [0]},
                {"n": "A Critic", "ty": "c", "f": [0, 1]},
            ],
        }
    )
    assert acclaim.parse_ballots(text) == [
        Fact(title_key="mulhollanddrive", year=2001, directors="David Lynch", who="A Director")
    ]


@pytest.mark.parametrize(
    "session, listed, expected",
    [
        ("Barry Jenkins’s  Closet Picks", ["Barry Jenkins’s  Closet Picks"], ["Barry Jenkins"]),
        ("Wim Wenders’ Closet Picks", ["Wim Wenders’ Closet Picks"], ["Wim Wenders"]),
        ("Ari Aster’s Closet Picks 2023", ["Ari Aster’s Closet Picks 2023"], ["Ari Aster"]),
        ("Josh and Benny Safdie’s Closet Picks", ["Josh", "Benny Safdie"], ["Josh Safdie", None]),
        ("Björk’s Closet Picks", ["Björk"], ["Björk"]),
    ],
)
def test_closet_guests_get_their_full_name(session, listed, expected):
    text = "session,celebrity,film,director,year\n" + "".join(
        f"{session},{name},Heat,Michael Mann,1995\n" for name in listed
    )
    found = [fact.who for fact in acclaim.parse_closet(text)]
    assert found == [new or old for new, old in zip(expected, listed, strict=True)]


def test_the_greatest_films_are_placed_by_critics_votes(monkeypatch):
    monkeypatch.setattr(acclaim, "GREATEST", 2)
    votes = [("Vertigo", 9), ("Ordet", 7), ("Persona", 7), ("Heat", 1)]
    films = [{"t": t, "y": "1958", "d": "Someone", "cv": n, "dv": 50} for t, n in votes]
    found = acclaim.parse_greatest(json.dumps({"films": films}))
    assert [(f.title_key, f.place) for f in found] == [("vertigo", 1), ("ordet", 2), ("persona", 2)]


def test_only_placed_films_are_among_the_best_of_a_year():
    films = [{"t": "Anora", "d": "Sean Baker, US", "r": 2}, {"t": "Other", "d": "X", "r": None}]
    assert acclaim.parse_year(json.dumps({"year": 2024, "films": films})) == [
        Fact(title_key="anora", year=2024, directors="Sean Baker, US", place=2)
    ]


CAHIERS = """
{| class="wikitable"
! colspan="5" |1981<ref name="x">{{Cite web|url=https://a.test|title=Top 10}}</ref>
|-
! rowspan="2" |1.
|''[[The Aviator's Wife]]''
| ''La Femme de l'aviateur''||[[Éric Rohmer]]
| rowspan="2" |France
|-
| colspan="2" |''[[Francisca (film)|Francisca]]''
|[[Manoel de Oliveira]]
|-
!3.
|''[[Stalker (1979 film)|Stalker]]''
|Сталкер
|[[Andrei Tarkovsky]]
|Soviet Union
|-
! colspan="5" |1980s
|-
!1.
| colspan="2" |''[[Ran (film)|Ran]]''
|[[Akira Kurosawa]]
|Japan
|}
"""


def test_cahiers_lists_keep_both_titles_and_ties_and_skip_decades():
    found = acclaim.parse_cahiers(CAHIERS)
    assert [(f.title_key, f.year, f.place, f.directors) for f in found] == [
        ("theaviatorswife", 1981, 1, "Éric Rohmer"),
        ("lafemmedelaviateur", 1981, 1, "Éric Rohmer"),
        ("francisca", 1981, 1, "Manoel de Oliveira"),
        ("stalker", 1981, 3, "Andrei Tarkovsky"),
    ]


def test_prizes_are_read_from_wikidata():
    text = "film,prize\r\n496243,http://www.wikidata.org/entity/Q102427\r\nodd,x/Q1\r\n"
    assert acclaim.parse_prizes(text) == [Fact(tmdb_id=496243, prize="Q102427")]


def test_names_are_compared_without_accents_order_or_hyphens():
    assert person_key("Bong Joon-ho") == person_key("BONG Joon Ho")
    assert person_key("Paweł Pawlikowski") == person_key("Pawel Pawlikowski")


class Answer:
    def __init__(self, status=200, body=b"{}"):
        self.status_code, self.body = status, body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_content(self, size):
        yield self.body


@pytest.mark.parametrize(
    "answer", [Answer(503), Answer(body=b"<html>moved</html>"), Answer(body=b'{"films": 1}')]
)
def test_anything_but_the_list_is_an_error(monkeypatch, answer):
    monkeypatch.setattr(requests.Session, "get", lambda *a, **k: answer)
    with pytest.raises(AcclaimError):
        acclaim.fetch_ballots()


def test_an_endless_list_is_an_error(monkeypatch):
    monkeypatch.setattr(acclaim, "MAX_BYTES", 10)
    monkeypatch.setattr(requests.Session, "get", lambda *a, **k: Answer(body=b"x" * 11))
    with pytest.raises(AcclaimError):
        acclaim.fetch_closet()


def test_no_answer_is_an_error(monkeypatch):
    def fail(*args, **kwargs):
        raise requests.ConnectionError

    monkeypatch.setattr(requests.Session, "get", fail)
    with pytest.raises(AcclaimError):
        acclaim.fetch_prizes_won()
