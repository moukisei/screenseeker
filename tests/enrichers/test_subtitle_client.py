"""Reading the Streaming Availability API, without ever calling it."""

import pytest
import requests

from screenseeker.enrichers.subtitle_client import SubtitleClient, parse_subtitles
from screenseeker.exceptions import SubtitleAPIError, SubtitleQuotaError


def option(service, *languages, type="subscription", addon=None):
    found = {
        "service": {"name": service},
        "type": type,
        "subtitles": [{"closedCaptions": False, "locale": {"language": x}} for x in languages],
    }
    return {**found, "addon": {"name": addon}} if addon else found


def show(**countries):
    return {"streamingOptions": countries}


class TestParse:
    def test_reads_every_language_per_service_and_country(self):
        found = parse_subtitles(
            show(fr=[option("HBO Max", "eng", "fra")], gb=[option("Netflix", "eng")])
        )
        assert found == {("FR", "hbomax"): {"eng", "fra"}, ("GB", "netflix"): {"eng"}}

    def test_no_subtitles_listed_means_unknown(self):
        assert parse_subtitles(show(fr=[option("Canal+")])) == {("FR", "canalplus"): None}

    def test_rentals_are_ignored(self):
        assert parse_subtitles(show(fr=[option("Apple TV", "eng", type="rent")])) == {}

    def test_two_listings_of_one_service_are_combined(self):
        found = parse_subtitles(show(fr=[option("Netflix", "fra"), option("Netflix", "eng")]))
        assert found == {("FR", "netflix"): {"eng", "fra"}}

    def test_a_channel_is_not_the_service_itself(self):
        """Mulholland Drive: HBO Max has English subtitles, its Prime channel does not."""
        found = parse_subtitles(
            show(
                fr=[
                    option("Prime Video", "fra", type="addon", addon="HBO Max"),
                    option("HBO Max", "eng", "fra"),
                ]
            )
        )
        assert found == {
            ("FR", "hbomaxamazonchannel"): {"fra"},
            ("FR", "hbomax"): {"eng", "fra"},
        }

    def test_a_bundled_service_stands_in_only_when_its_own_app_is_not_listed(self):
        bundled = option("Canal+", "fra", type="addon", addon="Paramount+")
        assert parse_subtitles(show(fr=[bundled])) == {("FR", "paramountplus"): {"fra"}}
        assert parse_subtitles(show(fr=[option("Paramount+", "eng"), bundled])) == {
            ("FR", "paramountplus"): {"eng"}
        }


class Answer:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("not JSON")
        return self._body


class TestFetch:
    def fetch(self, monkeypatch, answer, key="abc"):
        seen = {}

        def get(session, url, timeout):
            seen.update(url=url, headers=dict(session.headers))
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(requests.Session, "get", get)
        with SubtitleClient(key) as client:
            return client.fetch(949), seen

    def test_asks_by_tmdb_id(self, monkeypatch):
        _, seen = self.fetch(monkeypatch, Answer(body=show()))
        assert seen["url"] == "https://streaming-availability.p.rapidapi.com/shows/movie%2F949"
        assert seen["headers"]["X-RapidAPI-Key"] == "abc"

    def test_a_key_from_the_provider_goes_to_the_provider(self, monkeypatch):
        _, seen = self.fetch(monkeypatch, Answer(body=show()), key="motn-key-abc")
        assert seen["url"] == "https://api.movieofthenight.com/v4/shows/movie%2F949"
        assert seen["headers"]["X-API-Key"] == "motn-key-abc"

    def test_an_unknown_film_has_no_answer(self, monkeypatch):
        assert self.fetch(monkeypatch, Answer(404))[0] == {}

    @pytest.mark.parametrize("status", [401, 403, 429])
    def test_a_refusal_stops_the_run(self, monkeypatch, status):
        with pytest.raises(SubtitleQuotaError):
            self.fetch(monkeypatch, Answer(status))

    @pytest.mark.parametrize(
        "answer",
        [
            Answer(500),
            Answer(200),
            Answer(200, {"streamingOptions": {"fr": [{}]}}),
            requests.ConnectionError("secret-in-url"),
        ],
    )
    def test_anything_else_is_one_failure(self, monkeypatch, answer):
        with pytest.raises(SubtitleAPIError) as caught:
            self.fetch(monkeypatch, answer)
        assert not isinstance(caught.value, SubtitleQuotaError)
        assert "secret" not in str(caught.value)
