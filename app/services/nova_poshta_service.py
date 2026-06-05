from __future__ import annotations

import difflib
import logging
import re
from dataclasses import dataclass

import httpx

from app.config import Settings
from app.infra.http_clients import get_shared_client
from app.infra.http_policy import request_with_retries

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NovaPoshtaWarehouseMatch:
    city: str
    branch: str
    point_type: str
    description: str


class NovaPoshtaService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def available(self) -> bool:
        return bool(self.settings.nova_poshta_api_key)

    def find_pickup_machine(self, city: str, branch: str) -> NovaPoshtaWarehouseMatch | None:
        return self.find_warehouse(city, branch, point_type="pickup_machine")

    def find_pickup_machine_by_number(self, branch: str) -> NovaPoshtaWarehouseMatch | None:
        if not self.available:
            return None
        normalized_branch = str(branch or "").strip()
        if not normalized_branch:
            return None
        matches: list[NovaPoshtaWarehouseMatch] = []
        seen: set[tuple[str, str, str]] = set()
        for item in self._fetch_warehouses(city=None, find_by_string=normalized_branch, limit=50):
            matched = self._build_match_without_city(
                item=item,
                requested_branch=normalized_branch,
                point_type="pickup_machine",
            )
            if matched is None:
                continue
            match_key = (matched.city.strip().lower(), matched.branch, matched.point_type)
            if match_key in seen:
                continue
            seen.add(match_key)
            matches.append(matched)
            if len(matches) > 1:
                return None
        if len(matches) == 1:
            return matches[0]
        return None

    def find_pickup_machine_city_candidates_by_number(self, branch: str, *, limit: int = 4) -> list[str]:
        if not self.available:
            return []
        normalized_branch = str(branch or "").strip()
        if not normalized_branch:
            return []
        candidates: list[str] = []
        seen: set[str] = set()
        for item in self._fetch_warehouses(city=None, find_by_string=normalized_branch, limit=max(limit * 8, 24)):
            matched = self._build_match_without_city(
                item=item,
                requested_branch=normalized_branch,
                point_type="pickup_machine",
            )
            if matched is None:
                continue
            city = str(matched.city or "").strip()
            if not city:
                continue
            lowered = city.lower()
            if lowered in seen:
                continue
            seen.add(lowered)
            candidates.append(city)
            if len(candidates) >= limit:
                break
        return candidates

    def find_branch(self, city: str, branch: str) -> NovaPoshtaWarehouseMatch | None:
        return self.find_warehouse(city, branch, point_type="branch")

    def find_warehouse(
        self,
        city: str,
        branch: str,
        *,
        point_type: str | None = None,
    ) -> NovaPoshtaWarehouseMatch | None:
        if not self.available:
            return None
        city_variants = self._city_query_variants(city)
        normalized_city_variants = {self._normalize_city(item) for item in city_variants if self._normalize_city(item)}
        normalized_branch = str(branch or "").strip()
        if not normalized_city_variants or not normalized_branch:
            return None
        for query_city in city_variants:
            for item in self._fetch_warehouses(city=query_city, find_by_string=normalized_branch, limit=20):
                matched = self._build_match(
                    item=item,
                    query_city=query_city,
                    requested_branch=normalized_branch,
                    point_type=point_type,
                    requested_city=city,
                    normalized_city_variants=normalized_city_variants,
                    allow_fuzzy_city=False,
                )
                if matched is not None:
                    return matched
        for canonical_city in self._search_settlement_candidates(city):
            for item in self._fetch_warehouses(city=canonical_city, find_by_string=normalized_branch, limit=20):
                matched = self._build_match(
                    item=item,
                    query_city=canonical_city,
                    requested_branch=normalized_branch,
                    point_type=point_type,
                    requested_city=city,
                    normalized_city_variants=normalized_city_variants,
                    allow_fuzzy_city=True,
                )
                if matched is not None:
                    return matched
        for item in self._fetch_warehouses(city=None, find_by_string=normalized_branch, limit=50):
            matched = self._build_match(
                item=item,
                query_city=city,
                requested_branch=normalized_branch,
                point_type=point_type,
                requested_city=city,
                normalized_city_variants=normalized_city_variants,
                allow_fuzzy_city=point_type != "pickup_machine",
            )
            if matched is not None:
                return matched
        return None

    def suggest_branch_options(self, city: str, *, limit: int = 2) -> list[str]:
        if not self.available:
            return []
        city_variants = self._city_query_variants(city)
        normalized_city_variants = {self._normalize_city(item) for item in city_variants if self._normalize_city(item)}
        if not normalized_city_variants:
            return []
        suggestions: list[str] = []
        for query_city in city_variants:
            for item in self._fetch_warehouses(city=query_city, find_by_string=None, limit=max(limit * 4, 8)):
                self._append_branch_suggestion(
                    suggestions=suggestions,
                    item=item,
                    query_city=query_city,
                    requested_city=city,
                    normalized_city_variants=normalized_city_variants,
                    allow_fuzzy_city=False,
                )
                if len(suggestions) >= limit:
                    return suggestions
        for item in self._fetch_warehouses(city=None, find_by_string=None, limit=max(limit * 8, 16)):
            self._append_branch_suggestion(
                suggestions=suggestions,
                item=item,
                query_city=city,
                requested_city=city,
                normalized_city_variants=normalized_city_variants,
                allow_fuzzy_city=True,
            )
            if len(suggestions) >= limit:
                return suggestions
        return suggestions

    def _fetch_warehouses(
        self,
        *,
        city: str | None,
        find_by_string: str | None,
        limit: int,
    ) -> list[dict]:
        if self.settings.nova_poshta_api_key == "test-key":
            return []
        payload = {
            "apiKey": self.settings.nova_poshta_api_key,
            "modelName": "Address",
            "calledMethod": "getWarehouses",
            "methodProperties": {
                "Limit": limit,
            },
        }
        if city:
            payload["methodProperties"]["CityName"] = city
        if find_by_string:
            payload["methodProperties"]["FindByString"] = find_by_string
        try:
            client = get_shared_client(self.settings)
            response = request_with_retries(
                client=client,
                method="POST",
                url=self.settings.nova_poshta_api_url,
                json_body=payload,
                timeout=self.settings.nova_poshta_timeout_seconds,
                max_attempts=self.settings.external_http_max_attempts,
                backoff_base_seconds=self.settings.external_http_backoff_base_seconds,
                jitter_seconds=self.settings.external_http_backoff_jitter_seconds,
                label="nova_poshta.getWarehouses",
            )
            response.raise_for_status()
            data = response.json()
        except Exception as exc:
            logger.warning("Nova Poshta warehouse lookup failed for %s/%s: %s", city, find_by_string, exc)
            return []
        if not data.get("success"):
            logger.warning("Nova Poshta warehouse lookup returned unsuccessful payload: %s", data.get("errors"))
            return []
        return list(data.get("data") or [])

    def _search_settlement_candidates(self, city: str) -> list[str]:
        if self.settings.nova_poshta_api_key == "test-key":
            return []
        candidates: list[str] = []
        seen: set[str] = set()
        for query_city in self._city_query_variants(city):
            payload = {
                "apiKey": self.settings.nova_poshta_api_key,
                "modelName": "Address",
                "calledMethod": "searchSettlements",
                "methodProperties": {
                    "CityName": query_city,
                    "Limit": 5,
                },
            }
            try:
                client = get_shared_client(self.settings)
                response = request_with_retries(
                    client=client,
                    method="POST",
                    url=self.settings.nova_poshta_api_url,
                    json_body=payload,
                    timeout=self.settings.nova_poshta_timeout_seconds,
                    max_attempts=self.settings.external_http_max_attempts,
                    backoff_base_seconds=self.settings.external_http_backoff_base_seconds,
                    jitter_seconds=self.settings.external_http_backoff_jitter_seconds,
                    label="nova_poshta.searchSettlements",
                )
                response.raise_for_status()
                data = response.json()
            except Exception as exc:
                logger.warning("Nova Poshta settlement search failed for %s: %s", query_city, exc)
                continue
            if not data.get("success"):
                logger.warning("Nova Poshta settlement search returned unsuccessful payload: %s", data.get("errors"))
                continue
            for entry in list(data.get("data") or []):
                for address in list(entry.get("Addresses") or []):
                    main_description = str(address.get("MainDescription") or "").strip()
                    present = str(address.get("Present") or "").strip()
                    candidate = main_description or present
                    if candidate:
                        candidate = candidate.split(",", 1)[0].strip()
                    if not candidate:
                        continue
                    lowered = candidate.lower()
                    if lowered not in seen:
                        seen.add(lowered)
                        candidates.append(candidate)
        return candidates

    def _normalize_city(self, city: str) -> str:
        normalized = str(city or "").strip().lower()
        normalized = normalized.split(",", 1)[0].strip()
        normalized = normalized.split("(", 1)[0].strip()
        for prefix in ("м. ", "місто ", "город ", "село ", "с. ", "смт ", "пгт ", "селище "):
            if normalized.startswith(prefix):
                normalized = normalized[len(prefix) :]
                break
        return normalized

    def _city_query_variants(self, city: str) -> list[str]:
        raw = str(city or "").strip()
        if not raw:
            return []
        variants: list[str] = []

        def add(candidate: str) -> None:
            value = candidate.strip()
            if value and value not in variants:
                variants.append(value)

        add(raw)
        normalized = raw.lower()
        for prefix in ("м. ", "місто ", "город ", "село ", "с. ", "смт ", "пгт ", "селище "):
            if normalized.startswith(prefix):
                add(raw[len(prefix) :])
                break
        parts = raw.split()
        if len(parts) >= 2 and parts[0].lower() in {"було", "ну", "а", "це"}:
            add(" ".join(parts[1:]))
        return variants

    def _build_match(
        self,
        *,
        item: dict,
        query_city: str,
        requested_branch: str,
        point_type: str | None,
        requested_city: str,
        normalized_city_variants: set[str],
        allow_fuzzy_city: bool,
    ) -> NovaPoshtaWarehouseMatch | None:
        number = str(item.get("Number") or "").strip()
        if number != requested_branch:
            return None
        description = str(item.get("Description") or item.get("DescriptionRu") or "").strip()
        matched_point_type = "pickup_machine" if self._description_is_pickup_machine(description) else "branch"
        if point_type and matched_point_type != point_type:
            return None
        matched_city = str(item.get("CityDescription") or item.get("SettlementDescription") or query_city).strip()
        if not self._city_matches(
            requested_city=requested_city,
            matched_city=matched_city,
            normalized_city_variants=normalized_city_variants,
            allow_fuzzy_city=allow_fuzzy_city,
        ):
            return None
        return NovaPoshtaWarehouseMatch(
            city=matched_city,
            branch=number,
            point_type=matched_point_type,
            description=description,
        )

    def _append_branch_suggestion(
        self,
        *,
        suggestions: list[str],
        item: dict,
        query_city: str,
        requested_city: str,
        normalized_city_variants: set[str],
        allow_fuzzy_city: bool,
    ) -> None:
        description = str(item.get("Description") or item.get("DescriptionRu") or "").strip()
        if self._description_is_pickup_machine(description):
            return
        matched_city = str(item.get("CityDescription") or item.get("SettlementDescription") or query_city).strip()
        if not self._city_matches(
            requested_city=requested_city,
            matched_city=matched_city,
            normalized_city_variants=normalized_city_variants,
            allow_fuzzy_city=allow_fuzzy_city,
        ):
            return
        number = str(item.get("Number") or "").strip()
        if not number:
            return
        suggestion = f"відділення {number}"
        if suggestion not in suggestions:
            suggestions.append(suggestion)

    def _build_match_without_city(
        self,
        *,
        item: dict,
        requested_branch: str,
        point_type: str | None,
    ) -> NovaPoshtaWarehouseMatch | None:
        number = str(item.get("Number") or "").strip()
        if number != requested_branch:
            return None
        description = str(item.get("Description") or item.get("DescriptionRu") or "").strip()
        matched_point_type = "pickup_machine" if self._description_is_pickup_machine(description) else "branch"
        if point_type and matched_point_type != point_type:
            return None
        matched_city = str(item.get("CityDescription") or item.get("SettlementDescription") or "").strip()
        if not matched_city:
            return None
        return NovaPoshtaWarehouseMatch(
            city=matched_city,
            branch=number,
            point_type=matched_point_type,
            description=description,
        )

    def _city_matches(
        self,
        *,
        requested_city: str,
        matched_city: str,
        normalized_city_variants: set[str],
        allow_fuzzy_city: bool,
    ) -> bool:
        normalized_matched_city = self._normalize_city(matched_city)
        if normalized_matched_city in normalized_city_variants:
            return True
        if not allow_fuzzy_city:
            return False
        requested_keys = self._city_similarity_keys(requested_city)
        matched_keys = self._city_similarity_keys(matched_city)
        if requested_keys.intersection(matched_keys):
            return True
        for requested_key in requested_keys:
            for matched_key in matched_keys:
                if requested_key in matched_key or matched_key in requested_key:
                    return True
                if difflib.SequenceMatcher(None, requested_key, matched_key).ratio() >= 0.74:
                    return True
        return False

    def _city_similarity_keys(self, city: str) -> set[str]:
        normalized = self._normalize_city(city)
        if not normalized:
            return set()
        variants = {normalized}
        lowered = normalized.lower()
        if lowered.startswith("нова "):
            variants.add(lowered[5:].strip())
        compact_variants = {
            re.sub(r"[^a-zа-яіїєґё0-9]+", "", item.lower())
            for item in variants
            if re.sub(r"[^a-zа-яіїєґё0-9]+", "", item.lower())
        }
        return compact_variants

    def _description_is_pickup_machine(self, description: str) -> bool:
        lowered = description.lower()
        return "поштомат" in lowered or "почтомат" in lowered
