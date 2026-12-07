import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from context import AgentContext, create_http_execution_context
from toolsets.gql_auth import (
    DEFAULT_GQL_AUTH_EMAIL,
    GQLAuthConfig,
    GQLTokenManager,
    _parse_compose_services_fallback,
    decode_jwt_exp,
    decode_jwt_expires_in,
    discover_gql_auth_from_compose,
    is_auth_error_response,
    parse_login_form,
    resolve_gql_auth_config,
    strip_bearer_prefix,
)


def _make_jwt(payload: dict[str, Any]) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"{header}.{body}.signature_placeholder"


class TestGQLAutoAuth(unittest.TestCase):
    def test_discover_gql_auth_from_compose_mapping_and_docker_host(self) -> None:
        compose_text = """
services:
  postgres:
    image: postgres:16
    ports:
      - "5432:5432"
  frontend:
    image: hrbolek/frontend:0.11.0
    ports:
      - "33001:8000"
    environment:
      ADMIN_DEFAULT_EMAIL: "admin.team@example.org"
      ADMIN_DEFAULT_PASSWORD: "secret-dev-password" # inline comment
      DEMO: "True"
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docker-compose.yml").write_text(compose_text, encoding="utf-8")

            local_info = discover_gql_auth_from_compose(
                root,
                gql_endpoint="http://localhost:33008/gql",
                running_in_docker=False,
            )
            self.assertEqual(local_info["username"], "admin.team@example.org")
            self.assertEqual(local_info["password"], "secret-dev-password")
            self.assertEqual(local_info["auth_url"], "http://localhost:33001")
            self.assertEqual(local_info["compose_file"], "docker-compose.yml")

            docker_info = discover_gql_auth_from_compose(
                root,
                gql_endpoint="http://host.docker.internal:33008/gql",
                running_in_docker=True,
            )
            self.assertEqual(docker_info["auth_url"], "http://host.docker.internal:33001")

    def test_parse_compose_services_fallback_list_env_and_interpolation(self) -> None:
        compose_text = """
services:
  auth_frontend:
    image: hrbolek/frontend:latest
    ports:
      - "${FRONTEND_PORT:-33009}:8000"
    environment:
      - DEMOUSER=${DEMO_EMAIL:-demo@example.org}
      - DEMOUSER_PASSWORD="demo-pass-123"
"""
        parsed = _parse_compose_services_fallback(compose_text)
        self.assertIn("auth_frontend", parsed)
        self.assertEqual(parsed["auth_frontend"]["environment"]["DEMOUSER"], "demo@example.org")
        self.assertEqual(parsed["auth_frontend"]["environment"]["DEMOUSER_PASSWORD"], "demo-pass-123")
        self.assertEqual(parsed["auth_frontend"]["ports"], ['"${FRONTEND_PORT:-33009}:8000"'])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yml").write_text(compose_text, encoding="utf-8")
            info = discover_gql_auth_from_compose(root, running_in_docker=True)
            self.assertEqual(info["username"], "demo@example.org")
            self.assertEqual(info["password"], "demo-pass-123")
            self.assertEqual(info["auth_url"], "http://host.docker.internal:33009")

    def test_resolve_gql_auth_config_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docker-compose.yml").write_text(
                """
services:
  frontend:
    image: hrbolek/frontend:0.11.0
    ports:
      - "33001:8000"
    environment:
      ADMIN_DEFAULT_EMAIL: compose.user@example.org
      ADMIN_DEFAULT_PASSWORD: compose-password
""",
                encoding="utf-8",
            )

            from_compose = resolve_gql_auth_config(
                workspace_dir=root,
                gql_endpoint="http://localhost:33008/gql",
                running_in_docker=False,
            )
            self.assertEqual(from_compose.username, "compose.user@example.org")
            self.assertEqual(from_compose.password, "compose-password")
            self.assertEqual(from_compose.auth_url, "http://localhost:33001")
            self.assertIn("docker-compose.yml", from_compose.source)

            overridden = resolve_gql_auth_config(
                auth_url="http://custom-auth:4000/",
                username="explicit@example.org",
                password="explicit-password",
                workspace_dir=root,
                running_in_docker=False,
            )
            self.assertEqual(overridden.auth_url, "http://custom-auth:4000")
            self.assertEqual(overridden.username, "explicit@example.org")
            self.assertEqual(overridden.password, "explicit-password")
            self.assertEqual(overridden.source, "env")

            # Empty directory falls back to gql_evolution defaults
            empty_dir = root / "empty"
            empty_dir.mkdir()
            fallback = resolve_gql_auth_config(
                workspace_dir=empty_dir,
                gql_endpoint="http://host.docker.internal:33008/gql",
                running_in_docker=True,
            )
            self.assertEqual(fallback.auth_url, "http://host.docker.internal:33001")
            self.assertEqual(fallback.username, DEFAULT_GQL_AUTH_EMAIL)

    def test_jwt_exp_decoding_strip_bearer_and_auth_error_detection(self) -> None:
        tok = _make_jwt({"sub": "u-1", "exp": 2000000000})
        self.assertEqual(decode_jwt_exp(tok), 2000000000.0)
        self.assertEqual(decode_jwt_exp(f"Bearer {tok}"), 2000000000.0)
        self.assertIsNone(decode_jwt_exp("not-a-jwt"))
        self.assertEqual(strip_bearer_prefix(' "Bearer abc.def.ghi" '), "abc.def.ghi")

        hrbolek_tok = _make_jwt({"token_type": "Bearer", "expires_in": 3600})
        self.assertIsNone(decode_jwt_exp(hrbolek_tok))
        self.assertEqual(decode_jwt_expires_in(hrbolek_tok), 3600.0)

        self.assertTrue(is_auth_error_response(401, {"data": None}))
        self.assertTrue(is_auth_error_response(403, None))
        self.assertTrue(is_auth_error_response(200, {"errors": [{"message": "User is not authenticated"}]}))
        self.assertTrue(is_auth_error_response(200, {"errors": [{"message": "JWT expired"}]}))
        self.assertFalse(is_auth_error_response(200, {"errors": [{"message": "Field 'foo' not found"}]}))
        self.assertFalse(is_auth_error_response(200, {"data": {"ok": True}}))

    def test_parse_login_form(self) -> None:
        html = """
        <html><body>
          <form action="/oauth/login2" method="post">
            <input type="hidden" name="csrf_token" value="xyz123" />
            <input type="email" name="user_email" />
            <input type="password" name="user_pass" />
            <button type="submit">Login</button>
          </form>
        </body></html>
        """
        parsed = parse_login_form(html, "http://localhost:33001/login")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        action_url, hidden, user_field, pass_field = parsed
        self.assertEqual(action_url, "http://localhost:33001/oauth/login2")
        self.assertEqual(hidden, {"csrf_token": "xyz123"})
        self.assertEqual(user_field, "user_email")
        self.assertEqual(pass_field, "user_pass")

    def test_token_manager_lazy_cache_and_expiry_refresh(self) -> None:
        now = [1000.0]
        issued_tokens = [
            _make_jwt({"exp": 1300.0, "n": 1}),
            _make_jwt({"token_type": "Bearer", "expires_in": 3600, "n": 2}),
            _make_jwt({"exp": 9000.0, "n": 3}),
        ]
        fetch_calls: list[GQLAuthConfig] = []

        async def fake_fetcher(cfg: GQLAuthConfig, timeout: float) -> str | None:
            fetch_calls.append(cfg)
            return issued_tokens[len(fetch_calls) - 1]

        ctx = AgentContext()
        mgr = GQLTokenManager(
            auto_auth=True,
            auth_url="http://localhost:33001",
            username="tester@example.org",
            password="super-secret-password",
            fetcher=fake_fetcher,
            on_token_updated=lambda tok: setattr(ctx, "authorization_token", tok),
            clock=lambda: now[0],
            refresh_leeway_seconds=60.0,
        )

        # Lazy: no login happened on initialization
        self.assertEqual(len(fetch_calls), 0)
        summary = mgr.describe_mode()
        self.assertIn("auto-auth", summary)
        self.assertNotIn("super-secret-password", summary)

        # First call fetches token 1 and caches it in RAM + updates AgentContext
        t1 = asyncio.run(mgr.get_token())
        self.assertEqual(t1, issued_tokens[0])
        self.assertEqual(ctx.authorization_token, issued_tokens[0])
        self.assertEqual(len(fetch_calls), 1)

        # Second call within validity window reuses RAM cache
        now[0] = 1200.0
        t1_cached = asyncio.run(mgr.get_token())
        self.assertEqual(t1_cached, issued_tokens[0])
        self.assertEqual(len(fetch_calls), 1)

        # Within refresh leeway (exp=1300, leeway=60 -> refresh at >=1240) triggers auto-refresh
        now[0] = 1250.0
        t2 = asyncio.run(mgr.get_token())
        self.assertEqual(t2, issued_tokens[1])
        self.assertEqual(ctx.authorization_token, issued_tokens[1])
        self.assertEqual(len(fetch_calls), 2)

        # Token 2 uses hrbolek/frontend `expires_in=3600` (valid until 1250+3600-60 = 4790)
        now[0] = 4700.0
        self.assertEqual(asyncio.run(mgr.get_token()), issued_tokens[1])
        self.assertEqual(len(fetch_calls), 2)

        now[0] = 4800.0
        t3 = asyncio.run(mgr.get_token())
        self.assertEqual(t3, issued_tokens[2])
        self.assertEqual(len(fetch_calls), 3)

        # Static token with auto_auth=False never invokes fetcher
        static_mgr = GQLTokenManager(
            static_token="Bearer static.jwt.token",
            auto_auth=False,
            fetcher=fake_fetcher,
        )
        self.assertEqual(asyncio.run(static_mgr.get_token()), "static.jwt.token")
        self.assertEqual(len(fetch_calls), 3)

    def test_http_executor_auto_auth_retry_on_401_and_open_endpoint(self) -> None:
        tokens = [_make_jwt({"exp": 9999999999, "v": 1}), _make_jwt({"exp": 9999999999, "v": 2})]
        fetch_count = [0]

        async def fake_fetcher(cfg: GQLAuthConfig, timeout: float) -> str | None:
            idx = fetch_count[0]
            fetch_count[0] += 1
            return tokens[idx]

        sent_headers: list[dict[str, str]] = []
        call_num = [0]

        async def fake_post(
            url: str,
            payload: dict[str, Any],
            headers: dict[str, str],
            timeout: float,
        ) -> tuple[int, dict[str, Any]]:
            sent_headers.append(headers)
            call_num[0] += 1
            if call_num[0] in (1, 2):
                return 200, {"data": {"ok": True}}
            if call_num[0] == 3:
                # Simulate server rejecting expired/revoked token
                return 401, {"data": None, "errors": [{"message": "Unauthorized"}]}
            # Retry with refreshed token succeeds
            return 200, {"data": {"retried": True}}

        mgr = GQLTokenManager(
            auto_auth=True,
            auth_url="http://localhost:33001",
            username="admin@example.org",
            password="pw",
            fetcher=fake_fetcher,
        )
        executor = create_http_execution_context(
            "http://localhost:33008/gql",
            token_manager=mgr,
            post_fn=fake_post,
        )

        # 1st call lazily fetches token[0] and sends both Authorization + Cookie headers
        r1 = asyncio.run(executor("{ ping }", None))
        self.assertEqual(r1, {"data": {"ok": True}})
        self.assertEqual(fetch_count[0], 1)
        self.assertEqual(sent_headers[0]["Authorization"], f"Bearer {tokens[0]}")
        self.assertEqual(sent_headers[0]["Cookie"], f"authorization={tokens[0]}")

        # 2nd call reuses cached token[0]
        r2 = asyncio.run(executor("{ ping }", None))
        self.assertEqual(r2, {"data": {"ok": True}})
        self.assertEqual(fetch_count[0], 1)

        # 3rd call hits 401 -> refreshes to token[1] -> retries and succeeds
        r3 = asyncio.run(executor("{ secure }", None))
        self.assertEqual(r3, {"data": {"retried": True}})
        self.assertEqual(fetch_count[0], 2)
        self.assertEqual(sent_headers[-1]["Authorization"], f"Bearer {tokens[1]}")

        # Unprotected endpoint still works even if auth server is unreachable
        async def failing_fetcher(cfg: GQLAuthConfig, timeout: float) -> str | None:
            raise RuntimeError("Auth service down")

        async def open_post(
            url: str,
            payload: dict[str, Any],
            headers: dict[str, str],
            timeout: float,
        ) -> tuple[int, dict[str, Any]]:
            return 200, {"data": {"public": True}}

        open_mgr = GQLTokenManager(auto_auth=True, fetcher=failing_fetcher)
        open_exec = create_http_execution_context(
            "http://localhost:33008/gql",
            token_manager=open_mgr,
            post_fn=open_post,
        )
        self.assertEqual(asyncio.run(open_exec("{ public }", None)), {"data": {"public": True}})

        # Protected endpoint returns clear auto-auth failure message when fetcher fails
        async def protected_post(
            url: str,
            payload: dict[str, Any],
            headers: dict[str, str],
            timeout: float,
        ) -> tuple[int, dict[str, Any]]:
            return 401, {"data": None, "errors": [{"message": "Unauthorized"}]}

        prot_exec = create_http_execution_context(
            "http://localhost:33008/gql",
            token_manager=open_mgr,
            post_fn=protected_post,
        )
        err_res = asyncio.run(prot_exec("{ secret }", None))
        err_messages = " ".join(e.get("message", "") for e in err_res.get("errors", []))
        self.assertIn("GQL auto-auth failed", err_messages)


if __name__ == "__main__":
    unittest.main()
