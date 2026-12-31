"""
Tests for the CLI.

The CLI is plumbing: set up, keep the mirror fresh, start the server. Browsing
and filtering live in the web UI and are tested there.
"""

from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from screenseeker.cli import cli
from screenseeker.database import get_session, init_db
from screenseeker.database.models import Film
from screenseeker.enrichers.enrichment_models import EnrichmentResult, TMDBMovieInfo
from screenseeker.services import FilmSummary, MemberOut
from screenseeker.services.enrichment import EnrichmentReport, FilmError, save_streaming_offers
from screenseeker.services.library import get_or_create_film
from screenseeker.services.sync import SyncReport
from tests.conftest import own

MOCK_CFG = {
    "letterboxd": {"username": "testuser"},
    "tmdb": {"api_key": "test_key", "rate_limit": 5.0, "language": "en-US"},
    "profile": {
        "base_country": "FR",
        "subscriptions": [],
        "vpn_country_priority": [],
        "max_vpn_suggestions": 3,
    },
}


def make_summary(title="Test Movie", year=2020, **overrides):
    fields = {
        "id": 1,
        "title": title,
        "year": year,
        "full_title": f"{title} ({year})" if year else title,
        "tmdb_id": 123,
    }
    fields.update(overrides)
    return FilmSummary(**fields)


class TestCommandSurface:
    """The CLI is deliberately small. Commands removed must stay removed."""

    def test_help(self):
        result = CliRunner().invoke(cli, ["--help"])
        assert result.exit_code == 0
        assert "ScreenSeeker" in result.output

    def test_version(self):
        assert CliRunner().invoke(cli, ["--version"]).exit_code == 0

    @classmethod
    def commands(cls):
        return {"config", "members", "sync", "refresh", "serve"}

    def test_exposes_only_the_plumbing_commands(self):
        result = CliRunner().invoke(cli, ["--help"])
        for name in self.commands():
            assert name in result.output

    def test_browsing_commands_are_gone(self):
        """These moved to the web UI; a stub left behind would be a trap."""
        for removed in ("search", "providers", "country", "watchlist", "watched", "report"):
            result = CliRunner().invoke(cli, [removed, "--help"])
            assert result.exit_code != 0, f"{removed} should no longer exist"

    def test_enrich_is_gone(self):
        """A never-checked film is stale, so refresh already covers it."""
        assert CliRunner().invoke(cli, ["enrich", "--help"]).exit_code != 0

    def test_db_group_is_gone(self):
        """Schema is Alembic's job, and reset was what destroyed the database."""
        assert CliRunner().invoke(cli, ["db", "--help"]).exit_code != 0


class TestConfigCommands:
    def test_config_help(self):
        assert CliRunner().invoke(cli, ["config", "--help"]).exit_code == 0

    @patch("screenseeker.cli.user_config.config_exists", return_value=False)
    def test_edit_without_config_fails(self, mock_exists):
        result = CliRunner().invoke(cli, ["config", "edit"])
        assert result.exit_code == 1
        assert "config init" in result.output

    def test_path_reports_locations(self):
        result = CliRunner().invoke(cli, ["config", "path"])
        assert result.exit_code == 0
        assert "config:" in result.output
        assert "database:" in result.output


def make_member(member_id=1, username="alice", display_name="Alice"):
    return MemberOut(id=member_id, letterboxd_username=username, display_name=display_name)


class TestSyncCommand:
    def test_help(self):
        assert CliRunner().invoke(cli, ["sync", "--help"]).exit_code == 0

    @patch("screenseeker.cli.init_db")
    @patch("screenseeker.cli.get_session")
    @patch("screenseeker.cli.members.list_members", return_value=[make_member()])
    @patch("screenseeker.cli.build_scraper")
    @patch("screenseeker.cli.ingest_watchlist")
    def test_reports_counts(self, mock_ingest, mock_scraper, mock_list, mock_session, mock_init):
        mock_ingest.return_value = SyncReport(
            member="Alice", scraped=10, added=3, existing=7, new_films=3, pages_scraped=2
        )

        result = CliRunner().invoke(cli, ["sync"])

        assert result.exit_code == 0
        assert "10 film(s) seen" in result.output
        assert "New to the library: 3" in result.output

    @patch("screenseeker.cli.init_db")
    @patch("screenseeker.cli.get_session")
    @patch("screenseeker.cli.members.list_members", return_value=[])
    def test_requires_a_member(self, mock_list, mock_session, mock_init):
        """Nobody to scrape is a setup problem, not an empty result."""
        result = CliRunner().invoke(cli, ["sync"])
        assert result.exit_code == 1
        assert "members add" in result.output

    @patch("screenseeker.cli.init_db")
    @patch("screenseeker.cli.get_session")
    @patch("screenseeker.cli.members.list_members", return_value=[make_member()])
    @patch("screenseeker.cli.build_scraper")
    @patch("screenseeker.cli.ingest_watchlist")
    def test_scrape_failure_exits_nonzero(
        self, mock_ingest, mock_scraper, mock_list, mock_session, mock_init
    ):
        mock_ingest.return_value = SyncReport(
            member="Alice", scraped=0, success=False, error_message="Letterboxd returned 503"
        )

        result = CliRunner().invoke(cli, ["sync"])

        assert result.exit_code == 1
        assert "503" in result.output

    @patch("screenseeker.cli.init_db")
    @patch("screenseeker.cli.get_session")
    @patch(
        "screenseeker.cli.members.list_members",
        return_value=[make_member(), make_member(2, "bob", "Bob")],
    )
    @patch("screenseeker.cli.build_scraper")
    @patch("screenseeker.cli.ingest_watchlist")
    def test_one_bad_account_does_not_sink_the_others(
        self, mock_ingest, mock_scraper, mock_list, mock_session, mock_init
    ):
        """A private or renamed profile costs that member, not the household."""
        mock_ingest.side_effect = [
            SyncReport(member="Alice", scraped=0, success=False, error_message="404 not found"),
            SyncReport(member="Bob", scraped=12, added=12, new_films=12),
        ]

        result = CliRunner().invoke(cli, ["sync"])

        assert result.exit_code == 0
        assert "12 film(s) seen" in result.output
        assert "Failed: 1 member(s)" in result.output

    @patch("screenseeker.cli.init_db")
    @patch("screenseeker.cli.get_session")
    @patch(
        "screenseeker.cli.members.list_members",
        return_value=[make_member(), make_member(2, "bob", "Bob")],
    )
    @patch("screenseeker.cli.build_scraper")
    @patch("screenseeker.cli.ingest_watchlist")
    def test_member_option_scrapes_only_that_person(
        self, mock_ingest, mock_scraper, mock_list, mock_session, mock_init
    ):
        mock_ingest.return_value = SyncReport(member="Bob", scraped=5, added=5, new_films=5)

        result = CliRunner().invoke(cli, ["sync", "--member", "bob"])

        assert result.exit_code == 0
        assert mock_ingest.call_count == 1
        assert mock_scraper.call_args.args == ("bob",)

    @patch("screenseeker.cli.init_db")
    @patch("screenseeker.cli.get_session")
    @patch("screenseeker.cli.members.list_members", return_value=[make_member()])
    def test_unknown_member_option_exits_nonzero(self, mock_list, mock_session, mock_init):
        result = CliRunner().invoke(cli, ["sync", "--member", "nobody"])
        assert result.exit_code == 1
        assert "No active member" in result.output


class TestRefreshCommand:
    def test_help(self):
        assert CliRunner().invoke(cli, ["refresh", "--help"]).exit_code == 0

    def test_cancelling_keeps_the_films_already_refreshed(self, monkeypatch):
        """It says "films already refreshed are saved". They have to be."""
        init_db()
        with get_session() as session:
            for title in ("Heat", "Casino"):
                film, _ = get_or_create_film(session, title, 1995)
                own(session, film)

        class Interrupted:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def enrich(self, title, year=None):
                if title == "Casino":
                    raise KeyboardInterrupt
                return EnrichmentResult(
                    query_title=title,
                    tmdb_movie=TMDBMovieInfo(tmdb_id=949, title=title, year=1995),
                    match_confidence="exact",
                )

        monkeypatch.setattr("screenseeker.cli.user_config.load_config", lambda: {})
        monkeypatch.setattr("screenseeker.cli.build_enricher", lambda cfg: Interrupted())

        result = CliRunner().invoke(cli, ["refresh", "--yes"])

        assert "already refreshed are saved" in result.output
        with get_session() as session:
            saved = {f.letterboxd_title: f.tmdb_id for f in session.query(Film)}
        assert saved == {"Heat": 949, "Casino": None}

    @patch("screenseeker.cli.user_config.load_config", return_value=MOCK_CFG)
    @patch("screenseeker.cli.init_db")
    @patch("screenseeker.cli.get_session")
    @patch("screenseeker.cli.enrichment.select_stale")
    def test_nothing_stale(self, mock_select, mock_session, mock_init, mock_cfg):
        mock_select.return_value = ([], 0)

        result = CliRunner().invoke(cli, ["refresh"])

        assert result.exit_code == 0
        assert "fresh" in result.output.lower()

    @pytest.mark.parametrize(
        "key, args, asked",
        [("abc", ["--yes"], [949]), ("", ["--yes"], []), ("abc", ["--dry-run"], [])],
    )
    def test_looks_up_subtitles_even_when_nothing_is_stale(self, monkeypatch, key, args, asked):
        """The first round takes several nights; TMDB is only stale once a week."""
        init_db()
        with get_session() as session:
            film, _ = get_or_create_film(session, "Heat", 1995)
            film.tmdb_id = 949
            film.last_checked = datetime.now(UTC)
            own(session, film)
            save_streaming_offers(
                session,
                film.id,
                [
                    {
                        "country_code": "FR",
                        "country_name": "France",
                        "provider_id": 8,
                        "provider_name": "Netflix",
                        "monetization_type": "flatrate",
                    }
                ],
            )

        seen = []
        subscription = {
            "provider_names": ["Netflix"],
            "vpn_enabled": False,
            "available_countries": "all",
        }
        cfg = {"profile": {"base_country": "FR", "subscriptions": [subscription]}}
        monkeypatch.setattr("screenseeker.cli.user_config.load_config", lambda: cfg)
        monkeypatch.setattr("screenseeker.settings.SUBTITLE_API_KEY", key)
        monkeypatch.setattr(
            "screenseeker.cli.SubtitleClient.fetch",
            lambda self, tmdb_id: seen.append(tmdb_id) or {},
        )

        result = CliRunner().invoke(cli, ["refresh", *args])

        assert result.exit_code == 0, result.output
        assert seen == asked

    @patch("screenseeker.cli.user_config.load_config", return_value=MOCK_CFG)
    @patch("screenseeker.cli.init_db")
    @patch("screenseeker.cli.get_session")
    @patch("screenseeker.cli.enrichment.select_stale")
    def test_dry_run_makes_no_changes(self, mock_select, mock_session, mock_init, mock_cfg):
        mock_select.return_value = ([make_summary(cache_age_days=30)], 1)

        result = CliRunner().invoke(cli, ["refresh", "--dry-run"])

        assert result.exit_code == 0
        assert "Dry run" in result.output

    @patch("screenseeker.cli.user_config.load_config", return_value=MOCK_CFG)
    @patch("screenseeker.cli.init_db")
    @patch("screenseeker.cli.get_session")
    @patch("screenseeker.cli.enrichment.select_stale")
    def test_never_checked_is_labelled(self, mock_select, mock_session, mock_init, mock_cfg):
        mock_select.return_value = ([make_summary(cache_age_days=None)], 1)

        result = CliRunner().invoke(cli, ["refresh", "--dry-run"])

        assert "never checked" in result.output

    @patch("screenseeker.cli.user_config.load_config", return_value=MOCK_CFG)
    @patch("screenseeker.cli.init_db")
    @patch("screenseeker.cli.get_session")
    @patch("screenseeker.cli.enrichment.select_stale")
    @patch("screenseeker.cli.build_enricher")
    @patch("screenseeker.cli.enrich_films")
    def test_reports_failures(
        self, mock_enrich, mock_build, mock_select, mock_session, mock_init, mock_cfg
    ):
        mock_select.return_value = ([make_summary()], 1)
        mock_enrich.return_value = EnrichmentReport(
            total=2,
            succeeded=1,
            failed=1,
            errors=[FilmError(film_id=2, title="Broken (2020)", error="404 from TMDB")],
        )

        result = CliRunner().invoke(cli, ["refresh", "--yes"])

        assert result.exit_code == 0
        assert "Refreshed 1" in result.output
        assert "Broken (2020)" in result.output
        assert "404 from TMDB" in result.output

    @patch("screenseeker.cli.user_config.load_config", return_value=MOCK_CFG)
    @patch("screenseeker.cli.init_db")
    @patch("screenseeker.cli.get_session")
    @patch("screenseeker.cli.enrichment.select_stale")
    def test_declining_the_prompt_does_nothing(
        self, mock_select, mock_session, mock_init, mock_cfg
    ):
        mock_select.return_value = ([make_summary()], 1)

        result = CliRunner().invoke(cli, ["refresh"], input="n\n")

        assert result.exit_code == 0
        assert "Cancelled" in result.output


class TestServeCommand:
    def test_help(self):
        result = CliRunner().invoke(cli, ["serve", "--help"])
        assert result.exit_code == 0
        assert "web" in result.output.lower()
