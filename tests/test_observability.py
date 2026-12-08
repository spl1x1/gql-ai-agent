import unittest

from observability import (
    ObservabilityHandle,
    configure_observability,
    normalize_otlp_traces_endpoint,
    parse_otlp_headers,
)


class TestObservabilityHelpers(unittest.TestCase):
    def test_normalize_otlp_traces_endpoint(self) -> None:
        self.assertEqual(
            normalize_otlp_traces_endpoint("http://phoenix:6006"),
            "http://phoenix:6006/v1/traces",
        )
        self.assertEqual(
            normalize_otlp_traces_endpoint("http://phoenix:6006/"),
            "http://phoenix:6006/v1/traces",
        )
        self.assertEqual(
            normalize_otlp_traces_endpoint("http://phoenix:6006/v1/traces"),
            "http://phoenix:6006/v1/traces",
        )
        self.assertEqual(
            normalize_otlp_traces_endpoint("https://app.phoenix.arize.com/s/team"),
            "https://app.phoenix.arize.com/s/team/v1/traces",
        )
        for bad in ("", "phoenix:6006", "ftp://phoenix:6006"):
            with self.assertRaises(ValueError):
                normalize_otlp_traces_endpoint(bad)

    def test_parse_otlp_headers(self) -> None:
        self.assertEqual(parse_otlp_headers(None), {})
        self.assertEqual(parse_otlp_headers("   "), {})
        self.assertEqual(
            parse_otlp_headers("Authorization=Bearer%20tok123, x-custom = val"),
            {"Authorization": "Bearer tok123", "x-custom": "val"},
        )

    def test_configure_observability_disabled_states(self) -> None:
        h1 = configure_observability(enabled=False, otlp_endpoint="http://phoenix:6006")
        self.assertFalse(h1.enabled)
        self.assertIn("ENABLE_OBSERVABILITY=false", h1.describe())
        h1.shutdown()

        h2 = configure_observability(enabled=True)
        self.assertFalse(h2.enabled)
        self.assertIn("no exporter configured", h2.describe())
        h2.shutdown()

    def test_observability_handle_describe(self) -> None:
        handle = ObservabilityHandle(
            enabled=True,
            backends=["otlp -> http://phoenix:6006/v1/traces"],
            project_name="gql-ai-agent",
            include_content=True,
        )
        desc = handle.describe()
        self.assertIn("enabled", desc)
        self.assertIn("http://phoenix:6006/v1/traces", desc)
        self.assertIn("project=gql-ai-agent", desc)


if __name__ == "__main__":
    unittest.main()
