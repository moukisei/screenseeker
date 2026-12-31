"""
Picking the right TMDB film for a Letterboxd title.

The cases are real ones that went wrong. Letterboxd dates a film by its
premiere, TMDB often a year later, so the search used to filter the right film
out and accept whatever was left.
"""

import pytest

from screenseeker.enrichers.matching import best_match, confidence, title_key
from screenseeker.enrichers.tmdb_enricher import TMDBEnricher


def movie(tmdb_id, title, year, votes=0, original=None):
    return {
        "id": tmdb_id,
        "title": title,
        "original_title": original or title,
        "release_date": f"{year}-06-01" if year else "",
        "vote_count": votes,
    }


class TestTitleKey:
    @pytest.mark.parametrize(
        "one, other",
        [
            ("Fiume o Morte!", "Fiume o morte!"),
            ("The 40 Year Old Virgin", "The 40 Year-Old Virgin"),
            ("Séance", "Seance"),
            ("Pride & Prejudice", "Pride and Prejudice"),
        ],
    )
    def test_spelling_does_not_matter(self, one, other):
        assert title_key(one) == title_key(other)

    def test_different_titles_stay_different(self):
        assert title_key("Shrek") != title_key("Shrek 2")

    def test_a_title_made_of_symbols_still_has_a_key(self):
        assert title_key("???") != title_key("!!!")

    def test_other_scripts_survive(self):
        assert title_key("千年女優") == "千年女優"


class TestConfidence:
    @pytest.mark.parametrize(
        "title, year, found, found_year, expected",
        [
            ("Heat", 1995, "Heat", 1995, "exact"),
            ("Heat", None, "Heat", 1995, "exact"),
            ("Kes", 1969, "Kes", 1970, "high"),
            ("Wake Up Dead Man", 2025, "Wake Up Dead Man: A Knives Out Mystery", 2025, "high"),
            # The right title a long way off is probably a remake.
            ("Séance", 2000, "Séance", 2004, "medium"),
            ("Raw", 2016, "Raw Sauce", 2016, "medium"),
            ("Sing Sing", 2023, "Let the Canary Sing", 2023, "low"),
            ("Kes", 1969, "The Lion Is Ready to Jump", 1969, "low"),
        ],
    )
    def test_levels(self, title, year, found, found_year, expected):
        assert confidence(title, year, [found], found_year) == expected

    def test_the_original_title_counts(self):
        assert confidence("Kairo", 2001, ["Pulse", "Kairo"], 2001) == "exact"


class TestBestMatch:
    def pick(self, title, year, *movies):
        found = best_match(title, year, list(movies))
        return (found[0]["id"], found[1]) if found else None

    def test_the_first_result_is_not_enough(self):
        assert self.pick(
            "Play", 2011, movie(1, "Passion Play", 2011, 200), movie(2, "Play", 2011, 90)
        ) == (2, "exact")

    def test_a_known_film_a_year_off_beats_an_obscure_namesake(self):
        """The feature and a 19-minute short share a title."""
        assert self.pick(
            "Under the Skin",
            2013,
            movie(1, "Under the Skin", 2013, 40),
            movie(2, "Under the Skin", 2014, 7000),
        ) == (2, "high")

    def test_the_right_year_wins_between_comparable_films(self):
        assert self.pick(
            "Funny Games",
            2007,
            movie(1, "Funny Games", 2008, 900),
            movie(2, "Funny Games", 2007, 500),
        ) == (2, "exact")

    def test_the_film_beats_its_making_of(self):
        assert self.pick(
            "Millennium Actress",
            2001,
            movie(1, "Millennium Actress: Tracks", 2001, 3),
            movie(2, "Millennium Actress", 2002, 800),
        ) == (2, "high")

    def test_the_full_title_beats_an_obscure_namesake(self):
        assert self.pick(
            "Precious",
            2009,
            movie(1, "Precious", 2009, 1),
            movie(2, "Precious: Based on the Novel 'Push' by Sapphire", 2009, 1500),
        ) == (2, "high")

    def test_nothing_when_no_title_fits(self):
        """Ten episodes of a series are not the series."""
        assert self.pick("Dekalog", 1989, movie(1, "Decalogue III", 1989, 100)) is None


class TestSearching:
    """Which searches are made, against a TMDB that answers per year."""

    @pytest.fixture
    def tmdb(self, monkeypatch):
        enricher = TMDBEnricher(api_key="k")
        enricher.by_year = {}
        enricher.asked = []

        def request(endpoint, params=None):
            if endpoint == "/search/movie":
                assert "primary_release_year" not in params
                enricher.asked.append(params.get("year"))
                return {"results": enricher.by_year.get(params.get("year"), [])}
            tmdb_id = int(endpoint.rsplit("/", 1)[1])
            found = next(m for ms in enricher.by_year.values() for m in ms if m["id"] == tmdb_id)
            return {**found, "watch/providers": {"results": {}}}

        monkeypatch.setattr(enricher, "_make_request", request)
        return enricher

    def test_a_clear_match_takes_one_search(self, tmdb):
        tmdb.by_year = {"1969": [movie(9, "Butch Cassidy", 1969, 9000), movie(1, "Kes", 1970, 500)]}

        result = tmdb.enrich("Kes", 1969)

        assert (result.tmdb_movie.tmdb_id, result.match_confidence) == (1, "high")
        assert tmdb.asked == ["1969"]

    def test_an_obscure_match_is_checked_against_the_neighbouring_years(self, tmdb):
        tmdb.by_year = {
            "2013": [movie(1, "Under the Skin", 2013, 4)],
            "2014": [movie(2, "Under the Skin", 2014, 7000)],
        }

        assert tmdb.enrich("Under the Skin", 2013).tmdb_movie.tmdb_id == 2

    def test_a_guess_is_reported_as_one(self, tmdb):
        tmdb.by_year = {"2016": [movie(1, "Raw Sauce", 2016, 5)]}

        result = tmdb.enrich("Raw", 2016)

        assert (result.success, result.match_confidence) == (True, "medium")

    def test_no_fitting_title_is_no_match(self, tmdb):
        tmdb.by_year = {"1989": [movie(1, "Decalogue III", 1989, 100)]}

        result = tmdb.enrich("Dekalog", 1989)

        assert result.success is False
        assert result.tmdb_movie is None

    def test_watch_history_only_uses_good_matches(self, tmdb):
        tmdb.by_year = {
            "2016": [movie(1, "Raw Sauce", 2016, 5)],
            "1969": [movie(2, "Kes", 1970, 500)],
        }

        assert tmdb.find_movie_id("Raw", 2016) is None
        assert tmdb.find_movie_id("Kes", 1969) == 2
