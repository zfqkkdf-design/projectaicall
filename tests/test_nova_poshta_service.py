import unittest
from unittest.mock import patch

from app.config import Settings
from app.services.nova_poshta_service import NovaPoshtaService
from app.services import nova_poshta_service as np_module


class NovaPoshtaServiceTests(unittest.TestCase):
    def test_suggest_branch_options_retries_with_stripped_noisy_city_prefix(self) -> None:
        service = NovaPoshtaService(Settings(nova_poshta_api_key="test-key"))

        def fake_fetch(*, city: str, find_by_string: str | None, limit: int) -> list[dict]:
            if city == "Було Орлик":
                return []
            if city == "Орлик":
                return [
                    {
                        "Number": "4",
                        "Description": "Відділення №4",
                        "SettlementDescription": "Орлик",
                    },
                    {
                        "Number": "7",
                        "Description": "Відділення №7",
                        "SettlementDescription": "Орлик",
                    },
                ]
            return []

        with patch.object(service, "_fetch_warehouses", side_effect=fake_fetch):
            suggestions = service.suggest_branch_options("Було Орлик", limit=2)

        self.assertEqual(suggestions, ["відділення 4", "відділення 7"])

    def test_find_branch_fuzzy_matches_settlement_from_broader_branch_lookup(self) -> None:
        service = NovaPoshtaService(Settings(nova_poshta_api_key="test-key"))

        def fake_fetch(*, city: str | None, find_by_string: str | None, limit: int) -> list[dict]:
            if city == "смт Галичина" and find_by_string == "3":
                return []
            if city == "Галичина" and find_by_string == "3":
                return []
            if city is None and find_by_string == "3":
                return [
                    {
                        "Number": "3",
                        "Description": "Відділення №3",
                        "SettlementDescription": "смт Нова Галещина",
                    },
                    {
                        "Number": "3",
                        "Description": "Відділення №3",
                        "SettlementDescription": "Галич",
                    },
                ]
            return []

        with patch.object(service, "_fetch_warehouses", side_effect=fake_fetch):
            match = service.find_branch("смт Галичина", "3")

        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match.city, "смт Нова Галещина")
        self.assertEqual(match.branch, "3")

    def test_find_branch_retries_with_search_settlement_candidate(self) -> None:
        service = NovaPoshtaService(Settings(nova_poshta_api_key="test-key"))

        def fake_fetch(*, city: str | None, find_by_string: str | None, limit: int) -> list[dict]:
            if city == "смт Новодолещина" and find_by_string == "3":
                return []
            if city == "Новодолещина" and find_by_string == "3":
                return []
            if city == "смт Нова Галещина" and find_by_string == "3":
                return [
                    {
                        "Number": "3",
                        "Description": "Відділення №3",
                        "SettlementDescription": "смт Нова Галещина",
                    }
                ]
            return []

        with patch.object(service, "_fetch_warehouses", side_effect=fake_fetch), patch.object(
            service,
            "_search_settlement_candidates",
            return_value=["смт Нова Галещина"],
        ):
            match = service.find_branch("смт Новодолещина", "3")

        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match.city, "смт Нова Галещина")
        self.assertEqual(match.branch, "3")

    def test_search_settlement_candidates_prefers_main_description_and_strips_present_suffix(self) -> None:
        service = NovaPoshtaService(Settings(nova_poshta_api_key="prod-key", nova_poshta_api_url="http://example.com"))

        class _FakeResponse:
            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict:
                return {
                    "success": True,
                    "data": [
                        {
                            "Addresses": [
                                {
                                    "Present": "Кривий Ріг, Дніпропетровська обл.",
                                    "MainDescription": "Кривий Ріг",
                                }
                            ]
                        }
                    ],
                }

        with patch.object(np_module, "request_with_retries", return_value=_FakeResponse()), patch.object(
            np_module, "get_shared_client", return_value=None
        ):
            candidates = service._search_settlement_candidates("Кривой Рог")

        self.assertEqual(candidates, ["Кривий Ріг"])

    def test_find_pickup_machine_matches_via_search_settlements_for_nearly_correct_city_and_exact_number(self) -> None:
        service = NovaPoshtaService(Settings(nova_poshta_api_key="test-key"))

        def fake_fetch(*, city: str | None, find_by_string: str | None, limit: int) -> list[dict]:
            if find_by_string != "64268":
                return []
            if city in {"Кривий Ріг", "Кривий Ріг, Дніпропетровська обл."}:
                return [
                    {
                        "Number": "64268",
                        "Description": "Поштомат №64268",
                        "SettlementDescription": "Кривий Ріг",
                    }
                ]
            return []

        with patch.object(service, "_fetch_warehouses", side_effect=fake_fetch), patch.object(
            service,
            "_search_settlement_candidates",
            return_value=["Кривий Ріг"],
        ):
            match = service.find_pickup_machine("Кривой Рог", "64268")

        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match.city, "Кривий Ріг")
        self.assertEqual(match.branch, "64268")
        self.assertEqual(match.point_type, "pickup_machine")

    def test_find_pickup_machine_does_not_fuzzy_match_in_cityless_fallback(self) -> None:
        service = NovaPoshtaService(Settings(nova_poshta_api_key="test-key"))

        def fake_fetch(*, city: str | None, find_by_string: str | None, limit: int) -> list[dict]:
            if find_by_string != "64268":
                return []
            if city is None:
                return [
                    {
                        "Number": "64268",
                        "Description": "Поштомат №64268",
                        "SettlementDescription": "Кривий Ріг",
                    }
                ]
            return []

        with patch.object(service, "_fetch_warehouses", side_effect=fake_fetch), patch.object(
            service,
            "_search_settlement_candidates",
            return_value=[],
        ):
            match = service.find_pickup_machine("Кривой Рог", "64268")

        self.assertIsNone(match)


if __name__ == "__main__":
    unittest.main()
