import pytest

from screenseeker.enrichers.provider_names import provider_key


@pytest.mark.parametrize(
    "typed, tmdb",
    [
        ("Disney+", "Disney Plus"),
        ("Disneyplus", "Disney+"),
        ("Prime Video", "Amazon Prime Video"),
        ("Prime Video", "Amazon Prime Video with Ads"),
        ("Paramount+", "Paramount Plus Premium"),
        ("Apple TV+", "Apple TV"),
        ("Canal+", "CANAL+"),
        ("Netflix", "Netflix Standard with Ads"),
    ],
)
def test_spellings_of_one_service_match(typed, tmdb):
    assert provider_key(typed) == provider_key(tmdb)


@pytest.mark.parametrize(
    "owned, other",
    [
        ("Paramount+", "Paramount+ Amazon Channel"),
        ("Prime Video", "Amazon Prime Video Free with Ads"),
        ("AMC+", "AMC"),
        ("Apple TV+", "Apple TV Amazon Channel"),
    ],
)
def test_separate_subscriptions_stay_separate(owned, other):
    assert provider_key(owned) != provider_key(other)
