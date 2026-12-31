"""
Subtitles: when the API is asked, and what the lists do with its answers.

The quota is small, so most of these are about requests that must not happen.
"""

from datetime import UTC, datetime, timedelta

import pytest

from screenseeker import settings
from screenseeker.database.models import Film, StreamingOffer, SubtitleCheck, SubtitleRequests
from screenseeker.exceptions import SubtitleAPIError, SubtitleQuotaError
from screenseeker.services import library, subtitles, watch
from tests.services.test_tonight import make_film

PROFILE = {
    "base_country": "FR",
    "subscriptions": [
        {"provider_names": ["Netflix"], "vpn_enabled": True, "available_countries": "all"},
        {
            "provider_names": ["Canal+"],
            "vpn_enabled": False,
            "available_countries": ["FR"],
            "bundle_includes": ["HBO Max"],
        },
    ],
    "vpn_country_priority": ["US", "GB"],
    "max_vpn_suggestions": 3,
    "subtitle_language": "eng",
}
WITHOUT_KEY = {**PROFILE, "subtitle_language": ""}


class FakeClient:
    """Answers from a dict; an exception as the answer is raised."""

    def __init__(self, answers=None, default=None):
        self.answers = answers or {}
        self.default = {} if default is None else default
        self.asked = []

    def fetch(self, tmdb_id):
        self.asked.append(tmdb_id)
        answer = self.answers.get(tmdb_id, self.default)
        if isinstance(answer, Exception):
            raise answer
        return answer


def run(session, client, profile=PROFILE):
    return subtitles.check_subtitles(
        session, client, watch.watchable_films(session, profile), profile
    )


def add_offer(session, film, country, provider):
    session.add(
        StreamingOffer(
            film_id=film.id,
            country_code=country,
            country_name=country,
            provider_id=1,
            provider_name=provider,
            monetization_type="flatrate",
            checked_at=datetime.now(UTC),
        )
    )
    session.commit()


def remove_offers(session, film):
    session.query(StreamingOffer).filter(StreamingOffer.film_id == film.id).delete()
    session.commit()


def age(session, tmdb_id, days):
    session.get(SubtitleCheck, tmdb_id).checked_at = datetime.now(UTC) - timedelta(days=days)
    session.commit()


HOME = [("FR", "Canal+", "flatrate")]
YES = {("FR", "canalplus"): {"eng", "fra"}}
NO = {("FR", "canalplus"): {"fra"}}


class TestWhatIsAsked:
    def test_only_films_a_subscription_shows(self, test_session):
        make_film(test_session, "Home", tmdb_id=1, offers=HOME)
        make_film(
            test_session, "Through the VPN", tmdb_id=2, offers=[("GB", "Netflix", "flatrate")]
        )
        make_film(test_session, "Not ours", tmdb_id=3, offers=[("FR", "Disney Plus", "flatrate")])
        make_film(test_session, "Rental", tmdb_id=4, offers=[("FR", "Canal+", "rent")])
        make_film(test_session, "No VPN there", tmdb_id=5, offers=[("KR", "Netflix", "flatrate")])
        make_film(test_session, "Canal+ abroad", tmdb_id=6, offers=[("GB", "Canal+", "flatrate")])
        make_film(test_session, "Nobody's", tmdb_id=7, offers=HOME, owners=())
        doubtful = make_film(test_session, "Wrong film?", tmdb_id=8, offers=HOME)
        doubtful.match_confidence = "medium"
        test_session.commit()

        client = FakeClient()
        run(test_session, client)

        assert client.asked == [1, 2]

    def test_nothing_new_means_no_request(self, test_session):
        make_film(test_session, "Home", tmdb_id=1, offers=HOME)
        test_session.commit()
        run(test_session, FakeClient(default=NO))

        again = FakeClient()
        run(test_session, again)

        assert again.asked == []

    def test_a_film_joining_another_service_is_asked_about_again(self, test_session):
        film = make_film(test_session, "Home", tmdb_id=1, offers=HOME)
        test_session.commit()
        run(test_session, FakeClient(default=YES))
        add_offer(test_session, film, "FR", "Netflix")

        client = FakeClient()
        run(test_session, client)

        assert client.asked == [1]

    def test_a_film_coming_back_counts_as_new(self, test_session):
        film = make_film(test_session, "Home", tmdb_id=1, offers=HOME)
        test_session.commit()
        run(test_session, FakeClient(default=YES))
        remove_offers(test_session, film)
        run(test_session, FakeClient())
        add_offer(test_session, film, "FR", "Canal+")

        client = FakeClient()
        run(test_session, client)

        assert client.asked == [1]

    @pytest.mark.parametrize(
        "answer, days, asked",
        [(NO, 31, [1]), ({}, 31, [1]), (NO, 29, []), (YES, 400, [])],
        ids=["without", "unknown", "too soon", "already has them"],
    )
    def test_films_without_the_subtitles_are_retried_monthly(
        self, test_session, answer, days, asked
    ):
        make_film(test_session, "Home", tmdb_id=1, offers=HOME)
        test_session.commit()
        run(test_session, FakeClient(default=answer))
        age(test_session, 1, days)

        client = FakeClient()
        run(test_session, client)

        assert client.asked == asked

    def test_new_films_come_before_retries_and_home_before_the_vpn(self, test_session):
        make_film(test_session, "Retry", tmdb_id=1, offers=HOME)
        test_session.commit()
        run(test_session, FakeClient(default=NO))
        age(test_session, 1, 31)
        make_film(test_session, "VPN", tmdb_id=2, offers=[("US", "Netflix", "flatrate")])
        make_film(test_session, "New", tmdb_id=3, offers=HOME)
        test_session.commit()

        client = FakeClient()
        run(test_session, client)

        assert client.asked == [3, 2, 1]


class TestTheDailyLimit:
    @pytest.fixture
    def five_films(self, test_session, monkeypatch):
        monkeypatch.setattr(settings, "SUBTITLE_REQUESTS_PER_DAY", 3)
        for i in range(1, 6):
            make_film(test_session, f"Film {i}", tmdb_id=i, offers=HOME)
        test_session.commit()

    def test_runs_on_one_day_share_it(self, test_session, five_films):
        first, second = FakeClient(default=NO), FakeClient(default=NO)

        report = run(test_session, first)
        run(test_session, second)

        assert first.asked == [1, 2, 3]
        assert second.asked == []
        assert (report.checked, report.waiting) == (3, 2)

    def test_the_rest_follow_the_next_day(self, test_session, five_films):
        run(test_session, FakeClient(default=NO))
        test_session.query(SubtitleRequests).one().day = "2026-01-01"
        test_session.commit()

        client = FakeClient(default=NO)
        run(test_session, client)

        assert client.asked == [4, 5]

    def test_failed_requests_count(self, test_session, five_films):
        client = FakeClient({1: SubtitleAPIError("down"), 2: SubtitleAPIError("down")}, NO)
        report = run(test_session, client)

        assert client.asked == [1, 2, 3]
        assert test_session.query(SubtitleRequests).one().count == 3
        assert report.checked == 1
        assert len(report.errors) == 2

    def test_a_refusal_ends_the_run_at_once(self, test_session, five_films):
        client = FakeClient(default=SubtitleQuotaError("limit reached"))
        report = run(test_session, client)

        assert client.asked == [1]
        assert report.errors == ["limit reached"]

    def test_a_dead_api_is_left_alone(self, test_session, five_films, monkeypatch):
        monkeypatch.setattr(settings, "SUBTITLE_REQUESTS_PER_DAY", 30)
        client = FakeClient(default=SubtitleAPIError("down"))
        run(test_session, client)
        assert client.asked == [1, 2, 3]

    def test_the_limit_cannot_exceed_the_free_plan(self):
        assert settings.SUBTITLE_REQUESTS_PER_DAY * 31 < 1000

    def test_a_failure_keeps_the_old_answer(self, test_session):
        film = make_film(test_session, "Home", tmdb_id=1, offers=HOME)
        test_session.commit()
        run(test_session, FakeClient(default=YES))
        add_offer(test_session, film, "FR", "Netflix")
        run(test_session, FakeClient(default=SubtitleAPIError("down")))

        assert watch.tonight_marks(test_session, [film.id], profile=PROFILE)[film.id].subtitles == (
            "yes"
        )

        client = FakeClient()
        run(test_session, client)
        assert client.asked == [1]


def marks(session, film):
    """(Library, Tonight) as (provider, subtitles, VPN country) or None."""
    found = []
    for lookup in (watch.library_marks, watch.tonight_marks):
        mark = lookup(session, [film.id], profile=PROFILE).get(film.id)
        found.append((mark.provider, mark.subtitles, mark.vpn_country) if mark else None)
    return tuple(found)


class TestWhatIsShown:
    def test_the_service_with_subtitles_is_preferred(self, test_session):
        offers = [("FR", "Canal+", "flatrate"), ("FR", "HBO Max", "flatrate")]
        film = make_film(test_session, "Mulholland Drive", tmdb_id=1, offers=offers)
        test_session.commit()
        run(
            test_session,
            FakeClient(default={("FR", "canalplus"): None, ("FR", "hbomax"): {"eng", "fra"}}),
        )

        assert marks(test_session, film) == (("HBO Max", "yes", None),) * 2
        _, strategy = watch.find_watch_options(test_session, film.id, profile=PROFILE)
        assert [(o.provider, o.subtitles) for o in strategy.base_country_others] == [
            ("Canal+", "unknown")
        ]

    def test_only_the_library_turns_to_the_vpn(self, test_session):
        offers = [("FR", "Canal+", "flatrate"), ("US", "Netflix", "flatrate")]
        film = make_film(test_session, "Heat", tmdb_id=1, offers=offers)
        test_session.commit()
        run(test_session, FakeClient(default={**NO, ("US", "netflix"): {"eng"}}))

        assert marks(test_session, film) == (("Netflix", "yes", "US"), ("Canal+", "no", None))

    def test_the_first_vpn_country_with_subtitles_wins(self, test_session):
        offers = [("US", "Netflix", "flatrate"), ("GB", "Netflix", "flatrate")]
        film = make_film(test_session, "1917", tmdb_id=1, offers=offers)
        test_session.commit()
        run(
            test_session,
            FakeClient(default={("US", "netflix"): {"spa"}, ("GB", "netflix"): {"eng"}}),
        )

        assert marks(test_session, film) == (("Netflix", "yes", "GB"), None)

    def test_a_film_not_checked_yet_says_so(self, test_session):
        film = make_film(test_session, "New", tmdb_id=1, offers=HOME)
        test_session.commit()
        assert marks(test_session, film) == (("Canal+", "unknown", None),) * 2

    def test_changing_language_needs_no_request(self, test_session):
        film = make_film(test_session, "Home", tmdb_id=1, offers=HOME)
        test_session.commit()
        run(test_session, FakeClient(default=NO))

        french = {**PROFILE, "subtitle_language": "fra"}
        mark = watch.tonight_marks(test_session, [film.id], profile=french)[film.id]
        assert mark.subtitles == "yes"

    def test_without_a_key_nothing_changes(self, test_session):
        offers = [("FR", "Canal+", "flatrate"), ("FR", "HBO Max", "flatrate")]
        film = make_film(test_session, "Mulholland Drive", tmdb_id=1, offers=offers)
        abroad = make_film(test_session, "1917", tmdb_id=2, offers=[("US", "Netflix", "flatrate")])
        test_session.commit()
        run(test_session, FakeClient(default={("FR", "hbomax"): {"eng"}}))

        found = watch.library_marks(test_session, [film.id, abroad.id], profile=WITHOUT_KEY)

        assert found[film.id].provider == "Canal+"
        assert found[film.id].subtitles is None
        assert abroad.id not in found
        _, strategy = watch.find_watch_options(test_session, film.id, profile=WITHOUT_KEY)
        assert strategy.base_country_others == []
        assert [o.provider for o in strategy.vpn_options] == ["HBO Max"]

    def test_a_corrected_match_drops_the_other_films_subtitles(self, test_session):
        film = make_film(test_session, "Home", tmdb_id=1, offers=HOME)
        test_session.commit()
        run(test_session, FakeClient(default=YES))
        test_session.get(Film, film.id).tmdb_id = 2
        test_session.commit()

        assert marks(test_session, film)[1] == ("Canal+", "unknown", None)


class TestOrder:
    @pytest.fixture
    def three_films(self, test_session):
        make_film(test_session, "Alpha", tmdb_id=1, rating=9, offers=HOME)
        make_film(test_session, "Bravo", tmdb_id=2, rating=5, offers=HOME)
        make_film(test_session, "Charlie", tmdb_id=3, rating=7, offers=HOME)
        make_film(
            test_session, "Delta", tmdb_id=4, rating=1, offers=[("US", "Netflix", "flatrate")]
        )
        test_session.commit()
        run(
            test_session,
            FakeClient({2: YES, 3: YES, 4: {("US", "netflix"): {"eng"}}}, NO),
        )

    def test_tonight_puts_them_first_then_ranks_as_usual(self, test_session, three_films):
        def titles(profile):
            return [p.film.title for p in watch.tonight(test_session, profile=profile)]

        assert titles(PROFILE) == ["Charlie", "Bravo", "Alpha"]
        assert titles(WITHOUT_KEY) == ["Alpha", "Charlie", "Bravo"]

    def test_the_library_does_so_across_pages(self, test_session, three_films):
        first = watch.subtitled_films(test_session, PROFILE)
        pages = [
            library.list_films(test_session, sort="title", page=n, per_page=2, first=first)[0]
            for n in (1, 2)
        ]
        assert [f.title for page in pages for f in page] == ["Bravo", "Charlie", "Delta", "Alpha"]

    def test_a_film_that_left_the_service_is_not_first(self, test_session, three_films):
        remove_offers(test_session, test_session.query(Film).filter(Film.tmdb_id == 2).one())
        ids = watch.subtitled_films(test_session, PROFILE)
        titles = {f.letterboxd_title for f in test_session.query(Film).filter(Film.id.in_(ids))}
        assert titles == {"Charlie", "Delta"}
