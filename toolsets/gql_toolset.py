from __future__ import annotations

import json
from typing import Any

from context import AgentContext

try:
    from pydantic_ai import RunContext
    from pydantic_ai.toolsets import FunctionToolset
except ImportError:  # pragma: no cover - allows testing pure helpers without pydantic_ai
    RunContext = Any  # type: ignore[misc,assignment]
    FunctionToolset = Any  # type: ignore[misc,assignment]


def _format_gql_response(result: dict[str, Any], field_name: str | None = None) -> str:
    errors = result.get("errors")
    if errors:
        return f"GraphQL errors: {json.dumps(errors, default=str, ensure_ascii=False)}"
    data = result.get("data") or {}
    if field_name is None:
        return json.dumps(data, default=str, ensure_ascii=False, indent=2)
    value = data.get(field_name)
    if value is None or value == []:
        return f"No records returned for '{field_name}'."
    return json.dumps(value, default=str, ensure_ascii=False, indent=2)


async def _run_gql(
    ctx: RunContext[AgentContext],
    query: str,
    variables: dict[str, Any] | None = None,
    field_name: str | None = None,
) -> str:
    if ctx.deps.executor is None:
        return "GraphQL executor is not configured (set GQL_ENDPOINT)."
    result = await ctx.deps.executor(query, variables)
    return _format_gql_response(result, field_name=field_name)


def create_gql_toolset() -> FunctionToolset[AgentContext]:
    toolset = FunctionToolset[AgentContext]()

    @toolset.tool
    async def introspect_graphql_schema(ctx: RunContext[AgentContext]) -> str:
        """
        Inspect available Query and Mutation fields on the connected GraphQL subgraph.

        Use this first when working with any GraphQL subgraph to discover exact field names,
        arguments and return types before running custom GraphQL queries.
        """
        query = """
        query IntrospectRootOperations {
          __schema {
            queryType {
              name
              fields {
                name
                description
                args {
                  name
                  type { name kind ofType { name kind } }
                }
              }
            }
            mutationType {
              name
              fields {
                name
                description
                args {
                  name
                  type { name kind ofType { name kind } }
                }
              }
            }
          }
        }
        """
        return await _run_gql(ctx, query, field_name="__schema")

    @toolset.tool
    async def execute_graphql_query(
        ctx: RunContext[AgentContext],
        query: str,
        variables_json: str | None = None,
    ) -> str:
        """
        Execute an arbitrary GraphQL query or mutation against the connected subgraph.

        Args:
            query: Valid GraphQL query or mutation string.
            variables_json: Optional JSON-encoded dictionary of GraphQL variables.
        """
        variables: dict[str, Any] | None = None
        if variables_json:
            try:
                parsed = json.loads(variables_json)
            except json.JSONDecodeError as exc:
                return f"Invalid variables_json: {exc}"
            if not isinstance(parsed, dict):
                return "Invalid variables_json: expected a JSON object."
            variables = parsed
        return await _run_gql(ctx, query, variables=variables)

    @toolset.tool
    async def list_personal_data(
        ctx: RunContext[AgentContext],
        limit: int = 50,
    ) -> str:
        """Return personal data records stored in the gql_personalities subgraph."""
        query = """
        query PersonalDataPage($limit: Int!) {
          personalDataPage(limit: $limit) {
            id
            userId
            birthDate
            birthPlace
            citizenship
            nationality
            personalTitle
            note
          }
        }
        """
        return await _run_gql(ctx, query, {"limit": limit}, field_name="personalDataPage")

    @toolset.tool
    async def get_personal_data_by_id(
        ctx: RunContext[AgentContext],
        id: str,
    ) -> str:
        """Return a single personal data record identified by its UUID."""
        query = """
        query PersonalDataById($id: UUID!) {
          personalDataById(id: $id) {
            id
            userId
            birthDate
            birthPlace
            citizenship
            nationality
            personalTitle
            note
          }
        }
        """
        return await _run_gql(ctx, query, {"id": id}, field_name="personalDataById")

    @toolset.tool
    async def list_education_records(
        ctx: RunContext[AgentContext],
        limit: int = 50,
    ) -> str:
        """Return education history records stored in the gql_personalities subgraph."""
        query = """
        query EducationPage($limit: Int!) {
          educationPage(limit: $limit) {
            id
            personalityId
            institutionName
            studyProgram
            degree
            started
            finished
            graduated
            description
          }
        }
        """
        return await _run_gql(ctx, query, {"limit": limit}, field_name="educationPage")

    @toolset.tool
    async def get_education_by_id(
        ctx: RunContext[AgentContext],
        id: str,
    ) -> str:
        """Return a single education record identified by its UUID."""
        query = """
        query EducationById($id: UUID!) {
          educationById(id: $id) {
            id
            personalityId
            institutionName
            studyProgram
            degree
            started
            finished
            graduated
            description
          }
        }
        """
        return await _run_gql(ctx, query, {"id": id}, field_name="educationById")

    @toolset.tool
    async def list_certificates(
        ctx: RunContext[AgentContext],
        limit: int = 50,
    ) -> str:
        """Return certificate records stored in the gql_personalities subgraph."""
        query = """
        query CertificatePage($limit: Int!) {
          certificatePage(limit: $limit) {
            id
            personalityId
            certificateTypeId
            title
            issuer
            certificateNumber
            issued
            validTo
            level
            description
          }
        }
        """
        return await _run_gql(ctx, query, {"limit": limit}, field_name="certificatePage")

    @toolset.tool
    async def get_certificate_by_id(
        ctx: RunContext[AgentContext],
        id: str,
    ) -> str:
        """Return a single certificate record identified by its UUID."""
        query = """
        query CertificateById($id: UUID!) {
          certificateById(id: $id) {
            id
            personalityId
            certificateTypeId
            title
            issuer
            certificateNumber
            issued
            validTo
            level
            description
          }
        }
        """
        return await _run_gql(ctx, query, {"id": id}, field_name="certificateById")

    return toolset
