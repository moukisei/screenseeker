"""
Comparing streaming provider names.

People type "Disney+" or "Disneyplus"; TMDB says "Disney Plus". Every
comparison between a configured name and a TMDB name goes through here.

Reseller channels ("Paramount+ Amazon Channel") keep their own key on purpose:
they are separate subscriptions.
"""

import re

# Plan tiers of one service, stripped from the end of a name.
_TIER = re.compile(
    r"\s+(?:(?:standard|basic|premium|essential)(?:\s+with\s+ads)?|with\s+ads|kids)$"
)

# Renames and short forms that punctuation folding cannot derive.
_ALIASES = {
    "amazonprime": "primevideo",
    "amazonprimevideo": "primevideo",
    "prime": "primevideo",
    "appletvplus": "appletv",
    "canal": "canalplus",
    "mycanal": "canalplus",
    "disney": "disneyplus",
    "max": "hbomax",
    "paramount": "paramountplus",
}


def fold(name: str) -> str:
    """Case, spacing and punctuation removed; "+" reads as "plus"."""
    return re.sub(r"[\W_]+", "", name.casefold().replace("+", "plus"))


def provider_key(name: str) -> str:
    """The identity of a provider: equal keys mean the same subscription."""
    folded = fold(_TIER.sub("", name.casefold().strip()))
    return _ALIASES.get(folded, folded)
