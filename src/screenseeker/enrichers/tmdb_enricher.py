import time
from typing import Optional

import requests
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from ..enrichers.base import BaseEnricher
from ..enrichers.enrichment_models import EnrichmentResult, StreamingOffer, TMDBMovieInfo
from ..exceptions import TMDBAPIError, TMDBNotFoundError
from .matching import GOOD_MATCHES, WELL_KNOWN, best_match


class TMDBEnricher(BaseEnricher):
    """Enricher using TMDB API for streaming availability."""

    # Country code to name mapping (ISO 3166-1 alpha-2)
    COUNTRY_NAMES = {
        "US": "United States",
        "GB": "United Kingdom",
        "CA": "Canada",
        "FR": "France",
        "DE": "Germany",
        "IT": "Italy",
        "ES": "Spain",
        "BR": "Brazil",
        "MX": "Mexico",
        "AR": "Argentina",
        "AU": "Australia",
        "NZ": "New Zealand",
        "JP": "Japan",
        "KR": "South Korea",
        "IN": "India",
        "NL": "Netherlands",
        "BE": "Belgium",
        "CH": "Switzerland",
        "AT": "Austria",
        "SE": "Sweden",
        "NO": "Norway",
        "DK": "Denmark",
        "FI": "Finland",
        "PL": "Poland",
        "CZ": "Czech Republic",
        "PT": "Portugal",
        "IE": "Ireland",
        "ZA": "South Africa",
        "SG": "Singapore",
        "HK": "Hong Kong",
        "TW": "Taiwan",
        "TH": "Thailand",
        "ID": "Indonesia",
        "MY": "Malaysia",
        "PH": "Philippines",
        "VN": "Vietnam",
    }

    # Offer type mapping
    OFFER_TYPE_NAMES = {
        "flatrate": "Streaming (Subscription)",
        "rent": "Rent",
        "buy": "Buy",
        "free": "Free",
        "ads": "Free with Ads",
    }

    def __init__(self, api_key: str, rate_limit_per_second: float = 5.0, language: str = "en-US"):
        """
        Initialize TMDB enricher.

        Args:
            api_key: TMDB API key
            rate_limit_per_second: Maximum requests per second (default: 5)
            language: TMDB API language for metadata (default: en-US)
        """
        super().__init__()

        if not api_key:
            raise ValueError("TMDB API key is required")

        self.api_key = api_key
        self.base_url = "https://api.themoviedb.org/3"
        self.language = language
        self.rate_limit_delay = 1.0 / rate_limit_per_second  # Convert to delay between requests
        self.last_request_time = 0.0

        self.session = requests.Session()
        self.session.headers.update(
            {"Accept": "application/json", "User-Agent": "ScreenSeeker/1.0"}
        )

        self.logger.info(f"TMDB enricher initialized (rate limit: {rate_limit_per_second} req/s)")

    def _rate_limit(self):
        """Enforce rate limiting between requests."""
        elapsed = time.time() - self.last_request_time
        if elapsed < self.rate_limit_delay:
            sleep_time = self.rate_limit_delay - elapsed
            self.logger.debug(f"Rate limiting: sleeping {sleep_time:.3f}s")
            time.sleep(sleep_time)
        self.last_request_time = time.time()

    @retry(
        retry=retry_if_exception_type((requests.RequestException, requests.Timeout)),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    def _send(self, endpoint: str, params: dict) -> dict:
        """One rate-limited GET, retried. Its errors carry the API key."""
        self._rate_limit()

        self.logger.debug(f"TMDB API request: {endpoint}")

        response = self.session.get(
            f"{self.base_url}{endpoint}", params={**params, "api_key": self.api_key}, timeout=10
        )
        response.raise_for_status()

        return response.json()

    def _make_request(self, endpoint: str, params: Optional[dict] = None) -> dict:
        """
        Make a request to TMDB API with rate limiting and retries.

        Args:
            endpoint: API endpoint (e.g., "/search/movie")
            params: Query parameters

        Returns:
            JSON response as dictionary

        Raises:
            TMDBAPIError: When TMDB did not answer. Never swallow this into an
                empty result: "the request failed" and "there is nothing" lead
                to opposite writes.
        """
        try:
            return self._send(endpoint, params or {})
        except requests.RequestException as e:
            # Rewritten, not chained: requests puts the full URL in its
            # messages, and the API key is in the URL.
            status = e.response.status_code if e.response is not None else None
            reason = f"HTTP {status}" if status else type(e).__name__
            raise TMDBAPIError(f"TMDB request failed ({reason}).", status_code=status) from None

    def _find_movie(self, title: str, year: Optional[int] = None) -> Optional[tuple[dict, str]]:
        """
        The search result that fits best and how sure we are, or None.

        One search settles a clear match. An obscure or doubtful one is also
        looked for in the neighbouring years and without a year, in case the
        better-known film of that name is filed there.

        `year` covers every release a film had, the premiere included;
        `primary_release_year` would hide any film TMDB dates differently. The
        language is fixed because Letterboxd titles are the English ones.
        """
        years = [year, year + 1, year - 1, None] if year else [None]
        found: dict[int, dict] = {}
        match = None

        for candidate_year in years:
            params = {"query": title, "language": "en-US", "include_adult": "false"}
            if candidate_year:
                params["year"] = str(candidate_year)
            for movie in self._make_request("/search/movie", params).get("results", []):
                found.setdefault(movie["id"], movie)

            match = best_match(title, year, list(found.values()))
            if match and match[1] in GOOD_MATCHES:
                if (match[0].get("vote_count") or 0) >= WELL_KNOWN:
                    break

        if match:
            self.logger.info(f"Matched '{title}' ({year}) to {match[0]['id']}: {match[1]}")
        else:
            self.logger.warning(f"No TMDB match for '{title}' ({year})")
        return match

    def search_candidates(
        self, title: str, year: Optional[int] = None, limit: int = 6
    ) -> list[TMDBMovieInfo]:
        """
        Up to `limit` TMDB search results for a title, for a person to pick from.

        Unlike `_find_movie`, this returns every candidate rather than
        picking one - it backs the "the automatic match is wrong" correction
        flow, where the person looking at the results is the matcher.
        """
        params = {"query": title, "language": self.language, "include_adult": "false"}
        if year:
            params["year"] = str(year)

        data = self._make_request("/search/movie", params)
        return [self._parse_tmdb_movie(result) for result in data.get("results", [])[:limit]]

    def _get_or_none(self, endpoint: str, params: dict) -> Optional[dict]:
        """A request where "no such thing" is an answer and other failures raise."""
        try:
            return self._make_request(endpoint, params)
        except TMDBAPIError as e:
            if e.status_code == 404:
                return None
            raise

    def movie_bundle(self, tmdb_id: int) -> Optional[dict]:
        """A film with its credits, keywords and recommendations, in one request."""
        return self._get_or_none(
            f"/movie/{tmdb_id}",
            {"language": self.language, "append_to_response": "credits,keywords,recommendations"},
        )

    def person_credits(self, person_id: int) -> Optional[dict]:
        """Everything a person has acted in or worked on."""
        return self._get_or_none(f"/person/{person_id}/movie_credits", {"language": self.language})

    def keyword_movies(self, keyword_id: int, min_votes: int) -> list[dict]:
        """The best-rated films carrying a keyword."""
        data = self._get_or_none(
            "/discover/movie",
            {
                "language": self.language,
                "with_keywords": str(keyword_id),
                "sort_by": "vote_average.desc",
                "vote_count.gte": str(min_votes),
                "include_adult": "false",
            },
        )
        return (data or {}).get("results", [])

    def find_movie_id(self, title: str, year: Optional[int] = None) -> Optional[int]:
        """
        The TMDB id for a title, or None when nothing fits. Raises on failure.

        Doubtful matches are refused: recommending from the wrong film is
        worse than not using this one.
        """
        match = self._find_movie(title, year)
        return match[0]["id"] if match and match[1] in GOOD_MATCHES else None

    def enrich_by_id(self, tmdb_id: int) -> EnrichmentResult:
        """
        Enrich a film from a known TMDB id, skipping search entirely.

        For the manual-correction flow: a person already picked the right
        film, so there is no match to guess at - confidence is "exact" by
        definition of having been chosen rather than searched for.
        """
        details = self._get_movie_details(tmdb_id)
        if details is None:
            return EnrichmentResult(
                query_title=str(tmdb_id),
                query_year=None,
                match_confidence="none",
                success=False,
                error_message=f"TMDB has no movie with id {tmdb_id}.",
            )

        tmdb_movie = self._parse_tmdb_movie(details)
        streaming_offers = self._parse_streaming_offers(details["watch/providers"]["results"])

        return EnrichmentResult(
            query_title=tmdb_movie.title,
            query_year=tmdb_movie.year,
            tmdb_movie=tmdb_movie,
            match_confidence="exact",
            streaming_offers=streaming_offers,
            total_countries=len({offer.country_code for offer in streaming_offers}),
            total_providers=len({offer.provider_name for offer in streaming_offers}),
            success=True,
        )

    def _get_movie_details(self, movie_id: int) -> Optional[dict]:
        """
        Get a movie's full details and its watch providers in one request.

        `append_to_response=watch/providers` folds the providers into the
        details call, so runtime (details-only, absent from search results)
        costs no extra request over the providers fetch this replaces.

        Args:
            movie_id: TMDB movie ID

        Returns:
            The movie details dict, always with providers under
            "watch/providers". None when TMDB has no such movie.
        """
        details = self._get_or_none(f"/movie/{movie_id}", {"append_to_response": "watch/providers"})
        # Empty results mean "streams nowhere" and clear the film's offers, so
        # an answer missing the section altogether must not pass for that.
        if details is not None and "results" not in details.get("watch/providers", {}):
            raise TMDBAPIError(f"TMDB sent no availability for movie {movie_id}.")
        return details

    def _parse_tmdb_movie(self, movie_data: dict) -> TMDBMovieInfo:
        """Parse TMDB movie data into TMDBMovieInfo model."""
        release_date = movie_data.get("release_date") or ""
        year = int(release_date[:4]) if release_date and len(release_date) >= 4 else None

        return TMDBMovieInfo(
            tmdb_id=movie_data["id"],
            title=movie_data.get("title", ""),
            original_title=movie_data.get("original_title", ""),
            release_date=release_date or None,
            year=year,
            overview=movie_data.get("overview"),
            original_language=movie_data.get("original_language", "unknown"),
            poster_path=movie_data.get("poster_path"),
            backdrop_path=movie_data.get("backdrop_path"),
            vote_average=movie_data.get("vote_average"),
            vote_count=movie_data.get("vote_count"),
            popularity=movie_data.get("popularity"),
            # Present only on the details endpoint, so null when this is parsed
            # from a search result rather than a details fetch.
            runtime=movie_data.get("runtime"),
        )

    def _parse_streaming_offers(self, providers_by_country: dict) -> list[StreamingOffer]:
        """
        Parse TMDB watch providers data into StreamingOffer objects.

        Args:
            providers_by_country: TMDB providers data keyed by country code

        Returns:
            List of StreamingOffer objects
        """
        offers = []

        for country_code, country_data in providers_by_country.items():
            country_name = self.COUNTRY_NAMES.get(country_code, country_code)

            # TMDB gives one link per country - a page listing every way to
            # watch this film there, with working provider links. There is no
            # per-provider deep link in this endpoint, so every offer in the
            # country shares it. Without this, cards have a provider name but
            # nowhere to click.
            country_link = country_data.get("link")

            # TMDB provides: flatrate, rent, buy, free, ads
            for offer_type in ["flatrate", "rent", "buy", "free", "ads"]:
                providers = country_data.get(offer_type, [])

                for provider in providers:
                    offer = StreamingOffer(
                        country_code=country_code,
                        country_name=country_name,
                        provider_id=provider["provider_id"],
                        provider_name=provider["provider_name"],
                        offer_type=offer_type,
                        streaming_url=country_link,
                        logo_path=provider.get("logo_path"),
                        display_priority=provider.get("display_priority"),
                    )
                    offers.append(offer)

        self.logger.info(
            f"Parsed {len(offers)} streaming offers across {len(providers_by_country)} countries"
        )
        return offers

    def enrich(self, title: str, year: Optional[int] = None) -> EnrichmentResult:
        """
        Enrich a film with TMDB streaming availability data.

        Args:
            title: Film title
            year: Optional release year

        Returns:
            EnrichmentResult with streaming data. `success` is False only when
            TMDB answered and had no match.

        Raises:
            TMDBAPIError: When TMDB could not be asked
        """
        self.logger.info(f"Enriching: '{title}' ({year or 'no year'})")

        match = self._find_movie(title, year)
        if match is None:
            return EnrichmentResult(
                query_title=title,
                query_year=year,
                match_confidence="none",
                success=False,
                error_message=f"No TMDB match found for '{title}'",
            )

        # The search result names the match; the details call carries the
        # rest (runtime) plus the providers, folded in via append_to_response.
        movie, confidence = match
        details = self._get_movie_details(movie["id"])
        if details is None:
            raise TMDBNotFoundError(title, year)
        tmdb_movie = self._parse_tmdb_movie(details)

        streaming_offers = self._parse_streaming_offers(details["watch/providers"]["results"])

        # Calculate statistics
        unique_countries = len({offer.country_code for offer in streaming_offers})
        unique_providers = len({offer.provider_name for offer in streaming_offers})

        self.logger.info(
            f"Enrichment complete: {unique_countries} countries, "
            f"{unique_providers} providers, {len(streaming_offers)} total offers"
        )

        return EnrichmentResult(
            query_title=title,
            query_year=year,
            tmdb_movie=tmdb_movie,
            match_confidence=confidence,
            streaming_offers=streaming_offers,
            total_countries=unique_countries,
            total_providers=unique_providers,
            success=True,
        )

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Close session on exit."""
        self.session.close()
