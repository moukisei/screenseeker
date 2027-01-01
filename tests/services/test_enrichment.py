"""
Tests for TMDB enrichment and the write path behind it.

These moved here with the code, from tests/database/test_database.py: fetching
a film and persisting the result was a second service layer under services/,
and the database package now holds only models, engine and session.
"""

from datetime import UTC, datetime

import pytest

from screenseeker.database.models import Film, StreamingOffer, WatchlistEntry
from screenseeker.enrichers.enrichment_models import EnrichmentResult
from screenseeker.enrichers.enrichment_models import StreamingOffer as StreamingOfferPydantic
from screenseeker.enrichers.enrichment_models import TMDBMovieInfo
from screenseeker.services.enrichment import (
    enrich_films,
    rematch_film,
    save_streaming_offers,
    select_stale,
    stale_films,
    update_film_from_enrichment,
)
from screenseeker.services.library import (
    get_or_create_film,
    record_entry,
    retire_missing_entries,
)
from screenseeker.services.members import create_member
from screenseeker.services.models import FilmSummary


def create_test_tmdb_movie(tmdb_id=123, title="Test Movie", year=2020, runtime=100):
    """Helper to create a valid TMDBMovieInfo for testing."""
    return TMDBMovieInfo(
        tmdb_id=tmdb_id,
        title=title,
        original_title=title,
        year=year,
        release_date=f"{year}-01-15",
        overview="Test overview",
        original_language="en",
        poster_path="/test.jpg",
        backdrop_path=None,
        vote_average=8.5,
        vote_count=1200,
        popularity=100.0,
        runtime=runtime,
    )


def offers_for(session, film_id):
    return session.query(StreamingOffer).filter(StreamingOffer.film_id == film_id).all()


class TestUpdateFilmFromEnrichment:
    """Tests for update_film_from_enrichment function."""

    def test_updates_existing_film(self, test_session):
        """Test updating an existing film with new enrichment data."""
        film, _ = get_or_create_film(test_session, "Old Title", 2020)
        test_session.commit()

        tmdb_movie = create_test_tmdb_movie(tmdb_id=456, title="New Title")
        enrichment = EnrichmentResult(
            query_title="Test Movie",
            success=True,
            tmdb_movie=tmdb_movie,
            streaming_offers=[],
            match_confidence="exact",
            error_message=None,
        )

        updated_film = update_film_from_enrichment(test_session, film, enrichment)

        assert updated_film.tmdb_id == 456
        assert updated_film.tmdb_title == "New Title"
        assert updated_film.match_confidence == "exact"
        assert updated_film.runtime == 100
        assert updated_film.vote_count == 1200

    def test_two_rows_with_one_tmdb_id_are_merged(self, test_session):
        """
        Two rows resolving to one TMDB id are the same film, spelled two ways.

        That happens as soon as a household has more than one watchlist -
        Letterboxd omits the year on some entries - so the rows are folded
        together. Flagging them and moving on used to leave the losing row
        permanently without offers.
        """
        film1, _ = get_or_create_film(test_session, "Test Movie", 2020)
        film1.tmdb_id = 999
        test_session.commit()

        film2, _ = get_or_create_film(test_session, "Test Film", 2020)
        test_session.commit()
        orphaned_id = film2.id

        tmdb_movie = create_test_tmdb_movie(tmdb_id=999)
        enrichment = EnrichmentResult(
            query_title="Test Movie",
            success=True,
            tmdb_movie=tmdb_movie,
            streaming_offers=[],
            match_confidence="exact",
            error_message=None,
        )

        updated_film = update_film_from_enrichment(test_session, film2, enrichment)

        # The already-enriched row survives, so nothing is refetched.
        assert updated_film.id == film1.id
        assert updated_film.tmdb_id == 999
        assert updated_film.match_confidence == "exact"
        assert test_session.query(Film).filter(Film.id == orphaned_id).first() is None

    def test_merging_moves_the_entries_of_the_dropped_row(self, test_session):
        """The losing row's members keep wanting the film."""
        alice = create_member(test_session, "alice", display_name="Alice")
        bob = create_member(test_session, "bob", display_name="Bob")

        keeper, _ = get_or_create_film(test_session, "Heat", 1995)
        keeper.tmdb_id = 949
        record_entry(test_session, alice.id, keeper)

        loser, _ = get_or_create_film(test_session, "Heat: Director's Cut", 1995)
        record_entry(test_session, bob.id, loser)
        test_session.commit()

        enrichment = EnrichmentResult(
            query_title="Heat",
            success=True,
            tmdb_movie=create_test_tmdb_movie(tmdb_id=949, title="Heat", year=1995),
            streaming_offers=[],
            match_confidence="exact",
            error_message=None,
        )

        merged = update_film_from_enrichment(test_session, loser, enrichment)

        owners = {
            entry.member_id
            for entry in test_session.query(WatchlistEntry)
            .filter(WatchlistEntry.film_id == merged.id)
            .all()
        }
        assert owners == {alice.id, bob.id}


class TestSaveStreamingOffers:
    """Test save_streaming_offers function."""

    def test_saves_multiple_offers(self, test_session):
        """Test saving multiple streaming offers."""
        film, _ = get_or_create_film(test_session, "Test", 2020)
        test_session.commit()

        offers_data = [
            {
                "country_code": "US",
                "country_name": "United States",
                "provider_id": 8,
                "provider_name": "Netflix",
                "monetization_type": "flatrate",
            },
            {
                "country_code": "US",
                "country_name": "United States",
                "provider_id": 9,
                "provider_name": "Amazon",
                "monetization_type": "flatrate",
            },
        ]

        save_streaming_offers(test_session, film.id, offers_data, checked_at=datetime.now(UTC))

        offers = offers_for(test_session, film.id)
        assert len(offers) == 2


class TestStaleSelection:
    def test_a_film_nobody_lists_is_not_refreshed(self, test_session):
        """
        Refresh is the rate-limited half of the app. Fetching availability for
        a film the household has dropped spends that budget on an answer no
        page will ever show, and the nightly job would pay it every night.
        """
        alice = create_member(test_session, "alice")

        kept, _ = get_or_create_film(test_session, "Kept", 1999)
        dropped, _ = get_or_create_film(test_session, "Dropped", 1999)
        record_entry(test_session, alice.id, kept)
        record_entry(test_session, alice.id, dropped)
        retire_missing_entries(test_session, alice.id, {kept.id})
        test_session.commit()

        assert [f.letterboxd_title for f in stale_films(test_session)] == ["Kept"]

    def test_a_film_someone_still_lists_is_refreshed(self, test_session):
        alice = create_member(test_session, "alice")
        film, _ = get_or_create_film(test_session, "Kept", 1999)
        record_entry(test_session, alice.id, film)
        test_session.commit()

        selection, total = select_stale(test_session)

        assert [f.title for f in selection] == ["Kept"]
        assert total == 1


class FakeTMDB:
    """
    Search lands on `search_id` with `level`; a lookup by id returns that id.

    `titles` names the TMDB films; the rest are called Heat, 1995.
    """

    def __init__(self, search_id=1, level="exact", titles=None):
        self.search_id = search_id
        self.level = level
        self.titles = titles or {}
        self.offers = [
            StreamingOfferPydantic(
                country_code="FR",
                country_name="France",
                provider_id=8,
                provider_name="Netflix",
                offer_type="flatrate",
            )
        ]
        self.down = False
        self.gone = set()
        self.searches = 0

    def _result(self, tmdb_id, level):
        title, year = self.titles.get(tmdb_id, ("Heat", 1995))
        return EnrichmentResult(
            query_title=title,
            tmdb_movie=create_test_tmdb_movie(tmdb_id=tmdb_id, title=title, year=year),
            match_confidence=level,
            streaming_offers=self.offers,
        )

    def enrich(self, title, year=None):
        self.searches += 1
        if self.down:
            raise RuntimeError("TMDB is down")
        if self.search_id is None:
            return EnrichmentResult(query_title=title, match_confidence="none", success=False)
        return self._result(self.search_id, self.level)

    def enrich_by_id(self, tmdb_id):
        if self.down:
            raise RuntimeError("TMDB is down")
        if tmdb_id in self.gone:
            return EnrichmentResult(query_title="", match_confidence="none", success=False)
        return self._result(tmdb_id, "exact")


def refresh(session, tmdb, *films):
    summaries = [FilmSummary.from_film(f, offer_count=0, members=[]) for f in films]
    return enrich_films(session, tmdb, summaries)


class TestManualMatch:
    """Somebody picked the right film by hand. Nothing automatic may undo it."""

    def test_a_correction_survives_a_refresh(self, test_session):
        tmdb = FakeTMDB(search_id=1)
        film, _ = get_or_create_film(test_session, "Heat", 1995)
        refresh(test_session, tmdb, film)
        assert film.tmdb_id == 1

        rematch_film(test_session, tmdb, film, 2)
        refresh(test_session, tmdb, film)
        refresh(test_session, tmdb, film)

        assert film.tmdb_id == 2
        assert film.match_confidence == "manual"

    def test_a_correction_still_gets_fresh_availability(self, test_session):
        tmdb = FakeTMDB()
        film, _ = get_or_create_film(test_session, "Heat", 1995)
        rematch_film(test_session, tmdb, film, 2)
        film.last_checked = None

        tmdb.offers = []
        refresh(test_session, tmdb, film)

        assert offers_for(test_session, film.id) == []
        assert film.last_checked is not None

    def test_a_correction_survives_a_duplicate_merging_into_it(self, test_session):
        tmdb = FakeTMDB(search_id=2)
        film, _ = get_or_create_film(test_session, "Heat", 1995)
        rematch_film(test_session, tmdb, film, 2)
        twin, _ = get_or_create_film(test_session, "Heat!", 1995)

        refresh(test_session, tmdb, twin)
        tmdb.search_id = 1
        refresh(test_session, tmdb, film)

        assert film.tmdb_id == 2


class TestRefreshIsHonest:
    def test_offers_that_are_gone_are_removed(self, test_session):
        tmdb = FakeTMDB()
        film, _ = get_or_create_film(test_session, "Heat", 1995)
        refresh(test_session, tmdb, film)
        assert len(offers_for(test_session, film.id)) == 1

        tmdb.offers = []
        refresh(test_session, tmdb, film)

        assert offers_for(test_session, film.id) == []

    def test_a_failed_fetch_is_counted_and_leaves_the_film_as_it_was(self, test_session):
        tmdb = FakeTMDB()
        film, _ = get_or_create_film(test_session, "Heat", 1995)
        refresh(test_session, tmdb, film)
        checked = film.last_checked

        tmdb.down = True
        report = refresh(test_session, tmdb, film)

        assert (report.succeeded, report.failed) == (0, 1)
        assert film.last_checked == checked
        assert film.match_confidence == "exact"
        assert len(offers_for(test_session, film.id)) == 1


class TestKeepingAMatch:
    """Kes was right for months, then one refresh made it another film."""

    def test_a_good_match_is_not_searched_again(self, test_session):
        tmdb = FakeTMDB(search_id=1, level="high")
        film, _ = get_or_create_film(test_session, "Heat", 1995)
        refresh(test_session, tmdb, film)

        tmdb.search_id = 2
        refresh(test_session, tmdb, film)

        assert (film.tmdb_id, film.match_confidence, tmdb.searches) == (1, "high", 1)

    @pytest.mark.parametrize("level", ["medium", "none", None])
    def test_a_match_nobody_is_sure_of_is_searched_again(self, test_session, level):
        tmdb = FakeTMDB(search_id=2)
        film, _ = get_or_create_film(test_session, "Heat", 1995)
        film.tmdb_id, film.match_confidence = 1, level

        refresh(test_session, tmdb, film)

        assert (film.tmdb_id, film.match_confidence) == (2, "exact")

    def test_a_match_made_without_a_year_is_not_final(self, test_session):
        """The title alone cannot tell two films called Heat apart."""
        tmdb = FakeTMDB(search_id=1)
        film, _ = get_or_create_film(test_session, "Heat", None)
        refresh(test_session, tmdb, film)

        tmdb.search_id = 2
        refresh(test_session, tmdb, film)

        assert film.tmdb_id == 2

    def test_an_entry_tmdb_dropped_is_searched_again(self, test_session):
        tmdb = FakeTMDB(search_id=1)
        film, _ = get_or_create_film(test_session, "Heat", 1995)
        refresh(test_session, tmdb, film)

        tmdb.gone, tmdb.search_id = {1}, 2
        refresh(test_session, tmdb, film)

        assert film.tmdb_id == 2

    def test_a_dropped_entry_somebody_chose_is_a_failure(self, test_session):
        tmdb = FakeTMDB(search_id=1)
        film, _ = get_or_create_film(test_session, "Heat", 1995)
        rematch_film(test_session, tmdb, film, 2)

        tmdb.gone = {2}
        report = refresh(test_session, tmdb, film)

        assert report.failed == 1
        assert film.tmdb_id == 2

    def test_no_match_forgets_the_wrong_one(self, test_session):
        """Otherwise the wrong poster and offers stay under the right title."""
        tmdb = FakeTMDB(search_id=1, level="medium")
        film, _ = get_or_create_film(test_session, "Dekalog", 1989)
        refresh(test_session, tmdb, film)
        assert film.poster_path

        tmdb.search_id = None
        refresh(test_session, tmdb, film)

        assert (film.tmdb_id, film.poster_path, film.match_confidence) == (None, None, "none")
        assert offers_for(test_session, film.id) == []
        assert film.last_checked is not None


class TestMergingTakesTwoSureRows:
    """A merge deletes a row, and with it a film somebody listed."""

    def test_a_row_wrongly_holding_the_id_lets_go_of_it(self, test_session):
        tmdb = FakeTMDB(search_id=1)
        wrong, _ = get_or_create_film(test_session, "Sing Sing", 2023)
        wrong.tmdb_id, wrong.match_confidence = 1, None
        right, _ = get_or_create_film(test_session, "Heat", 1995)

        refresh(test_session, tmdb, right)

        assert right.tmdb_id == 1
        assert test_session.get(Film, wrong.id).tmdb_id is None
        assert wrong.last_checked is None

    def test_a_guess_does_not_swallow_a_film(self, test_session):
        tmdb = FakeTMDB(search_id=1)
        heat, _ = get_or_create_film(test_session, "Heat", 1995)
        refresh(test_session, tmdb, heat)
        other, _ = get_or_create_film(test_session, "Heat Wave", 1995)

        tmdb.level = "medium"
        refresh(test_session, tmdb, other)

        assert test_session.query(Film).count() == 2
        assert (heat.tmdb_id, other.tmdb_id, other.match_confidence) == (1, None, "none")
