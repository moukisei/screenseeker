"""The labels on the pages, and the setting behind them."""

import json
import re
from datetime import UTC, datetime

import pytest

from screenseeker import settings, user_config
from screenseeker.database.models import SubtitleCheck
from tests.web.conftest import make_film


@pytest.fixture
def films(db, profile):
    """One film per label, on Netflix in France."""
    profile["subtitle_language"] = "eng"
    for tmdb_id, (title, languages) in enumerate(
        {"Unsure": None, "Without": ["fra"], "With": ["eng"]}.items(), start=1
    ):
        make_film(db, title=title, tmdb_id=tmdb_id, offers=[("FR", "Netflix", "flatrate")])
        db.add(
            SubtitleCheck(
                tmdb_id=tmdb_id,
                languages=json.dumps({"FR:netflix": languages}),
                places="[]",
                checked_at=datetime.now(UTC),
            )
        )
    db.commit()


def labels(html):
    return re.findall(r'badge--subs-\w+"[^>]*>([^<]+)<', html)


@pytest.mark.parametrize("path", ["/", "/tonight"])
def test_lists_label_every_card(client, films, path):
    assert sorted(labels(client.get(path).text)) == ["EN subs", "EN subs ?", "No EN subs"]


def test_only_tonight_puts_subtitled_films_first(client, films):
    tonight = client.get("/tonight").text
    assert labels(tonight)[0] == "EN subs"
    assert "English subtitles first" in tonight

    library = client.get("/?sort=title&direction=desc").text
    assert labels(library) == ["No EN subs", "EN subs", "EN subs ?"]
    assert "subtitles first" not in library


def test_the_film_page_labels_the_option(client, films, db):
    assert labels(client.get("/film/3").text) == ["EN subs"]


def test_a_vpn_option_names_the_country(client, db, profile):
    profile["subtitle_language"] = "eng"
    make_film(db, offers=[("GB", "Netflix", "flatrate")])
    html = client.get("/").text
    assert '<span class="badge__name">Netflix</span>' in html
    assert '<span class="badge__vpn">GB · VPN</span>' in html


@pytest.mark.parametrize("path", ["/", "/tonight", "/film/3"])
def test_no_language_means_no_labels(client, films, profile, path):
    profile["subtitle_language"] = ""
    html = client.get(path).text
    assert labels(html) == []
    assert "subtitles first" not in html


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    monkeypatch.setattr(user_config, "CONFIG_PATH", path)
    monkeypatch.setattr(user_config, "CONFIG_DIR", tmp_path)
    return path


@pytest.mark.parametrize("sent, stored", [("fra", "fra"), ("", ""), ("nonsense", "")])
def test_the_profile_saves_the_language(client, config, sent, stored):
    client.post("/profile", data={"base_country": "FR", "subtitle_language": sent})
    assert user_config.load_config()["profile"]["subtitle_language"] == stored


def test_the_profile_shows_the_saved_language_and_a_missing_key(client, config, monkeypatch):
    monkeypatch.setattr(settings, "SUBTITLE_API_KEY", "")
    client.post("/profile", data={"base_country": "FR", "subtitle_language": "fra"})
    html = client.get("/profile").text
    assert '<option value="fra" selected>French</option>' in html
    assert "STREAMING_AVAILABILITY_API_KEY is not set" in html


def test_labels_need_a_key(monkeypatch):
    monkeypatch.setattr(settings, "SUBTITLE_API_KEY", "")
    cfg = {"profile": {"subtitle_language": "fra"}}
    assert user_config.get_subscription_profile(cfg)["subtitle_language"] == ""
    monkeypatch.setattr(settings, "SUBTITLE_API_KEY", "abc")
    assert user_config.get_subscription_profile(cfg)["subtitle_language"] == "fra"
    assert user_config.get_subscription_profile({})["subtitle_language"] == "eng"
