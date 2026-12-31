from typing import Callable, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from screenseeker.logger import get_logger

from ..enrichers.enrichment_models import EnrichmentResult, StreamingOffer
from .provider_names import provider_key

logger = get_logger(__name__)

# Whether an option has the subtitles the household needs.
SubtitleStatus = Literal["yes", "no", "unknown"]
# What to prefer among options that are otherwise equal.
_SUBTITLE_RANK = {"yes": 0, "unknown": 1, "no": 2, None: 1}


class WatchOption(BaseModel):
    """Represents a single way to watch a film."""

    model_config = ConfigDict(frozen=True)

    provider: str = Field(..., description="Provider name")
    country_code: str = Field(..., description="Country code (e.g., 'US')")
    country_name: str = Field(..., description="Country name")
    vpn_required: bool = Field(..., description="Whether VPN is needed")
    offer_type: str = Field(..., description="Offer type: flatrate, rent, buy, etc.")
    priority_score: int = Field(..., description="Priority score (lower is better)")
    via_bundle: Optional[str] = Field(None, description="If accessed via bundle (e.g., 'Canal+')")
    subtitles: Optional[SubtitleStatus] = Field(
        None, description="Subtitles in the household's language; None when not looked up"
    )

    @property
    def subtitle_rank(self) -> int:
        """Lower is better."""
        return _SUBTITLE_RANK[self.subtitles]


class WatchStrategy(BaseModel):
    """Complete watch strategy for a film."""

    # Best option (no VPN needed in base country)
    best_option: Optional[WatchOption] = Field(None, description="Best option (no VPN)")

    # The other subscriptions showing it at home. Only filled in when subtitles
    # are looked up, where it explains why best_option was preferred.
    base_country_others: list[WatchOption] = Field(
        default_factory=list, description="Other owned options, no VPN"
    )

    # VPN options on owned subscriptions
    vpn_options: list[WatchOption] = Field(default_factory=list, description="VPN options")

    # Other options in base country (rent/buy)
    base_country_alternatives: list[WatchOption] = Field(
        default_factory=list, description="Rent/buy in base country"
    )

    # All owned subscriptions options (for reference)
    all_owned_options: list[WatchOption] = Field(
        default_factory=list, description="All options on owned subscriptions"
    )

    # Streaming, but not on anything the user pays for.
    not_owned_options: list[WatchOption] = Field(
        default_factory=list, description="Available but not owned"
    )

    def has_any_option(self) -> bool:
        """Check if any watching option is available."""
        return bool(self.best_option or self.vpn_options or self.base_country_alternatives)


class WatchStrategyAnalyzer:
    """Analyzes enrichment results against user's subscription profile."""

    def __init__(self, subscription_profile: dict):
        """
        Initialize analyzer with subscription profile.

        Args:
            subscription_profile: Configuration dict with subscriptions and preferences
        """
        self.profile = subscription_profile
        self.base_country = subscription_profile["base_country"]
        self.subscriptions = subscription_profile["subscriptions"]
        self.vpn_priority = subscription_profile.get("vpn_country_priority", [])
        self.max_vpn_suggestions = subscription_profile.get("max_vpn_suggestions", 3)

        # Build provider name mappings
        self._build_provider_mappings()

        logger.info(
            f"Watch strategy analyzer initialized for {self.base_country} "
            f"with {len(self.subscriptions)} subscriptions"
        )

    def _build_provider_mappings(self):
        """Map each owned provider's key to its subscription."""
        self.owned_providers = {}  # provider_key -> subscription_info

        for sub in self.subscriptions:
            for provider_name in sub["provider_names"]:
                self.owned_providers[provider_key(provider_name)] = sub

            # Add bundle providers if applicable
            if "bundle_includes" in sub:
                for bundle_provider in sub["bundle_includes"]:
                    # Mark as bundle with parent info
                    self.owned_providers[provider_key(bundle_provider)] = {
                        **sub,
                        "is_bundle": True,
                        "bundle_parent": sub["provider_names"][0],
                    }

    def _match_provider(self, tmdb_provider: str) -> Optional[dict]:
        """The owned subscription covering a TMDB provider name, or None."""
        return self.owned_providers.get(provider_key(tmdb_provider))

    def _is_available_in_country(self, subscription: dict, country_code: str) -> bool:
        """Check if subscription is available in a country."""
        available = subscription.get("available_countries", [])

        if available == "all":
            return True

        return country_code in available

    def can_watch(self, provider_name: str, country_code: str) -> bool:
        """Whether a subscription offer there is one the user can play, VPN included."""
        subscription = self._match_provider(provider_name)
        if not subscription or not self._is_available_in_country(subscription, country_code):
            return False
        if country_code == self.base_country:
            return True
        return bool(subscription.get("vpn_enabled", False) and self.max_vpn_suggestions)

    def _get_country_priority_score(self, country_code: str) -> int:
        """
        Get priority score for a country (lower is better).

        Args:
            country_code: ISO country code

        Returns:
            Priority score (0 = highest priority)
        """
        try:
            return self.vpn_priority.index(country_code)
        except ValueError:
            # Not in priority list, assign low priority
            return len(self.vpn_priority) + 1000

    def _create_watch_option(
        self,
        offer: StreamingOffer,
        subscription: dict,
        vpn_required: bool,
        priority_score: int,
    ) -> WatchOption:
        """Create a WatchOption from a StreamingOffer."""
        via_bundle = None
        if subscription.get("is_bundle"):
            via_bundle = subscription.get("bundle_parent")

        return WatchOption(
            provider=offer.provider_name,
            country_code=offer.country_code,
            country_name=offer.country_name,
            vpn_required=vpn_required,
            offer_type=offer.offer_type,
            priority_score=priority_score,
            via_bundle=via_bundle,
        )

    # Sorts below every option the user can actually use.
    UNOWNED_PRIORITY = 9999

    def _as_unowned_option(self, offer) -> WatchOption:
        """Wrap an offer the user cannot use, so every list holds WatchOption."""
        return WatchOption(
            provider=offer.provider_name,
            country_code=offer.country_code,
            country_name=offer.country_name,
            vpn_required=False,
            offer_type=offer.offer_type,
            priority_score=self.UNOWNED_PRIORITY,
            via_bundle=None,
        )

    def analyze(self, enrichment_result: EnrichmentResult) -> WatchStrategy:
        """
        Analyze a fresh enrichment result.

        Thin wrapper over analyze_offers for the enrichment path.
        """
        if not enrichment_result.success or enrichment_result.match_confidence == "none":
            logger.warning("Cannot analyze: enrichment failed or no match")
            return WatchStrategy()

        return self.analyze_offers(enrichment_result.streaming_offers)

    def analyze_offers(
        self,
        streaming_offers: list,
        subtitles: Optional[Callable[[str, str], SubtitleStatus]] = None,
    ) -> WatchStrategy:
        """
        Rank offers against the user's subscriptions.

        Takes any offer objects exposing provider_name, country_code,
        country_name and offer_type, so it serves both the enricher's model
        and the persisted one without a conversion step.

        `subtitles` tells, for a country and a provider, whether the household's
        subtitles are there. Given it, options that have them come first.
        """
        logger.info(f"Analyzing watch strategy for {len(streaming_offers)} offers")

        # Classify all offers
        owned_flatrate_offers = []  # Subscription streaming
        not_owned_offers = []

        for offer in streaming_offers:
            # Only consider flatrate (subscription) for owned providers
            if offer.offer_type != "flatrate":
                continue

            # Try to match to owned subscription
            subscription = self._match_provider(offer.provider_name)

            if subscription and self._is_available_in_country(subscription, offer.country_code):
                owned_flatrate_offers.append((offer, subscription))
            else:
                # Either not subscribed, or subscribed but not valid in this
                # country (Canal+ outside France, say).
                not_owned_offers.append(self._as_unowned_option(offer))

        # Separate base country vs VPN options
        at_home = []
        vpn_options = []
        all_owned = []

        for offer, subscription in owned_flatrate_offers:
            vpn_enabled = subscription.get("vpn_enabled", False)
            in_base_country = offer.country_code == self.base_country

            # Calculate priority score
            if in_base_country:
                priority_score = 0  # Highest priority
            else:
                priority_score = self._get_country_priority_score(offer.country_code) + 1

            vpn_required = not in_base_country and vpn_enabled

            watch_option = self._create_watch_option(
                offer, subscription, vpn_required, priority_score
            )
            if subtitles:
                status = subtitles(offer.country_code, offer.provider_name)
                watch_option = watch_option.model_copy(update={"subtitles": status})

            all_owned.append(watch_option)

            # Categorize
            if in_base_country:
                at_home.append(watch_option)
            elif vpn_enabled:
                vpn_options.append(watch_option)

        # Subtitles decide first, then the order offers came in. Without
        # subtitles every rank is equal and the first offer is best.
        at_home.sort(key=lambda x: x.subtitle_rank)
        best_option = at_home[0] if at_home else None
        others = at_home[1:]
        if not subtitles:
            vpn_options = others + vpn_options
            others = []

        # Sort VPN options by priority and limit to max suggestions
        vpn_options.sort(key=lambda x: (x.subtitle_rank, x.priority_score))
        vpn_options = vpn_options[: self.max_vpn_suggestions]

        # Get rent/buy alternatives in base country
        base_country_alternatives = []
        for offer in streaming_offers:
            if offer.country_code == self.base_country and offer.offer_type in [
                "rent",
                "buy",
            ]:
                watch_option = WatchOption(
                    provider=offer.provider_name,
                    country_code=offer.country_code,
                    country_name=offer.country_name,
                    vpn_required=False,
                    offer_type=offer.offer_type,
                    priority_score=1000,  # Low priority
                    via_bundle=None,
                )
                base_country_alternatives.append(watch_option)

        strategy = WatchStrategy(
            best_option=best_option,
            base_country_others=others,
            vpn_options=vpn_options,
            base_country_alternatives=base_country_alternatives,
            all_owned_options=all_owned,
            not_owned_options=not_owned_offers,
        )

        logger.info(
            f"Strategy: best={bool(best_option)}, vpn={len(vpn_options)}, "
            f"rent/buy={len(base_country_alternatives)}"
        )

        return strategy
