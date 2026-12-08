import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from models_config import (
    is_likely_chat_model,
    parse_ai_models_json,
    parse_ai_models_list,
    resolve_model_specs,
)


class TestModelsConfig(unittest.TestCase):
    def test_is_likely_chat_model_filters_non_chat_models(self) -> None:
        for chat_model in (
            "gpt-5.4",
            "gpt-5.4-mini",
            "gpt-6-luna",
            "deepseek-v4.1-flash",
            "gemini-2.5-flash",
            "claude-sonnet-4-6",
            "o3-mini",
        ):
            self.assertTrue(is_likely_chat_model(chat_model), f"Expected chat model: {chat_model}")

        for non_chat in (
            "text-embedding-3-large",
            "qwen-image-2.1",
            "qwen-image-2.1-raw",
            "whisper-1",
            "tts-1-hd",
            "dall-e-3",
            "omni-moderation-latest",
            "bge-rerank-v2",
            "flux-dev",
        ):
            self.assertFalse(is_likely_chat_model(non_chat), f"Expected non-chat model: {non_chat}")

    def test_parse_ai_models_list_supports_auto_labels_and_dedup(self) -> None:
        use_auto, entries = parse_ai_models_list(
            "auto, gpt-5.4, GPT 6 Luna=gpt-6-luna; gpt-5.4-mini\ngpt-5.4"
        )
        self.assertTrue(use_auto)
        self.assertEqual(
            entries,
            [
                (None, "gpt-5.4"),
                ("GPT 6 Luna", "gpt-6-luna"),
                (None, "gpt-5.4-mini"),
            ],
        )

        use_auto_empty, entries_empty = parse_ai_models_list("")
        self.assertFalse(use_auto_empty)
        self.assertEqual(entries_empty, [])

    def test_parse_ai_models_json_inline_and_file_with_env_key(self) -> None:
        raw_items = [
            "gpt-6-luna",
            {
                "label": "Gemini 2.5 Flash",
                "model": "gemini-2.5-flash",
                "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
                "api_key_env": "TEST_GEMINI_KEY",
            },
            {
                "label": "Skipped Missing Env",
                "model": "claude-missing",
                "base_url": "https://example.invalid/v1",
                "api_key_env": "UNSET_TEST_KEY_999",
            },
        ]

        with mock.patch.dict(os.environ, {"TEST_GEMINI_KEY": "gem-key-123"}, clear=False):
            specs = parse_ai_models_json(
                json.dumps(raw_items),
                default_base_url="https://default.example/v1",
                default_api_key="def-key",
            )
            self.assertEqual(len(specs), 2)
            self.assertEqual(specs[0].model_name, "gpt-6-luna")
            self.assertEqual(specs[0].base_url, "https://default.example/v1")
            self.assertEqual(specs[1].label, "Gemini 2.5 Flash")
            self.assertEqual(specs[1].api_key, "gem-key-123")

            with tempfile.TemporaryDirectory() as tmp:
                cfg_file = Path(tmp) / "models.json"
                cfg_file.write_text(json.dumps({"models": raw_items}), encoding="utf-8")
                specs_from_file = parse_ai_models_json(
                    str(cfg_file),
                    default_base_url="https://default.example/v1",
                    default_api_key="def-key",
                )
                self.assertEqual(specs_from_file, specs)

    def test_resolve_model_specs_merges_primary_list_json_and_auto(self) -> None:
        def fake_discover(base_url: str, api_key: str) -> list[str]:
            return ["gpt-5.4", "deepseek-v4.1-flash", "gpt-6-luna"]

        specs = resolve_model_specs(
            primary_model="gpt-5.4",
            base_url="https://chat.example/api/",
            api_key="tok",
            ai_models="auto, gpt-5.4-mini",
            ai_models_json=json.dumps(
                [{"label": "Custom 6", "model": "gpt-6-luna"}]
            ),
            discoverer=fake_discover,
        )
        names = [s.model_name for s in specs]
        self.assertEqual(names, ["gpt-5.4", "gpt-5.4-mini", "gpt-6-luna", "deepseek-v4.1-flash"])
        self.assertEqual(specs[2].label, "Custom 6")


if __name__ == "__main__":
    unittest.main()
