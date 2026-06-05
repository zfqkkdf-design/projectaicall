import sys
import types
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import Settings
from app.services.llm_adapter import RuntimeLLMAdapter


class RuntimeLLMAdapterTests(unittest.TestCase):
    def test_none_provider_is_unavailable(self):
        adapter = RuntimeLLMAdapter(Settings(llm_provider="none"))

        self.assertFalse(adapter.available)

    def test_anthropic_provider_generates_text_via_adapter(self):
        class FakeTextBlock:
            def __init__(self, text: str) -> None:
                self.text = text

        class FakeMessage:
            def __init__(self, text: str) -> None:
                self.content = [FakeTextBlock(text)]

        class FakeMessagesAPI:
            def create(self, **kwargs):
                return FakeMessage('{"reply":"ok","suggested_action":"confirm_order"}')

        class FakeAnthropicClient:
            def __init__(self, api_key: str) -> None:
                self.api_key = api_key
                self.messages = FakeMessagesAPI()

        fake_module = types.SimpleNamespace(Anthropic=FakeAnthropicClient)
        original_module = sys.modules.get("anthropic")
        sys.modules["anthropic"] = fake_module
        try:
            adapter = RuntimeLLMAdapter(
                Settings(
                    llm_provider="anthropic",
                    anthropic_api_key="secret",
                    anthropic_model="claude-test",
                )
            )
            text = adapter.generate_text(system_prompt="system", user_prompt="user", max_output_tokens=64)
        finally:
            if original_module is not None:
                sys.modules["anthropic"] = original_module
            else:
                sys.modules.pop("anthropic", None)

        self.assertTrue(adapter.available)
        self.assertEqual(text, '{"reply":"ok","suggested_action":"confirm_order"}')


if __name__ == "__main__":
    unittest.main()
