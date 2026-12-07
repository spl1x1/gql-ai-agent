from __future__ import annotations

import json
import re
from typing import Any

from context import AgentContext

try:
    from pydantic_ai import RunContext
    from pydantic_ai.toolsets import FunctionToolset
except ImportError:  # pragma: no cover - allows testing pure helpers without pydantic_ai
    RunContext = Any  # type: ignore[misc,assignment]
    FunctionToolset = Any  # type: ignore[misc,assignment]

_GQL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_TYPE_REF_FRAGMENT = """
kind
name
ofType {
  kind
  name
  ofType {
    kind
    name
    ofType {
      kind
      name
    }
  }
}
"""

_ROOT_OPERATIONS_QUERY = f"""
query IntrospectRootOperations {{
  __schema {{
    queryType {{
      name
      fields {{
        name
        description
        args {{
          name
          description
          defaultValue
          type {{ {_TYPE_REF_FRAGMENT} }}
        }}
        type {{ {_TYPE_REF_FRAGMENT} }}
      }}
    }}
    mutationType {{
      name
      fields {{
        name
        description
        args {{
          name
          description
          defaultValue
          type {{ {_TYPE_REF_FRAGMENT} }}
        }}
        type {{ {_TYPE_REF_FRAGMENT} }}
      }}
    }}
  }}
}}
"""

_DESCRIBE_TYPE_QUERY = f"""
query DescribeGraphQLType($name: String!) {{
  __type(name: $name) {{
    kind
    name
    description
    interfaces {{ name }}
    fields {{
      name
      description
      args {{
        name
        description
        defaultValue
        type {{ {_TYPE_REF_FRAGMENT} }}
      }}
      type {{ {_TYPE_REF_FRAGMENT} }}
    }}
    inputFields {{
      name
      description
      defaultValue
      type {{ {_TYPE_REF_FRAGMENT} }}
    }}
    possibleTypes {{
      kind
      name
    }}
    enumValues {{
      name
      description
    }}
  }}
}}
"""

_EVOLUTION_SUFFIXES: tuple[tuple[str, str], ...] = (
    ("Page", "page"),
    ("ById", "by_id"),
    ("Insert", "insert"),
    ("Update", "update"),
    ("Delete", "delete"),
)


def _validate_gql_name(name: str, label: str = "field") -> str:
    cleaned = name.strip()
    if not _GQL_NAME_RE.match(cleaned):
        raise ValueError(f"Invalid GraphQL {label} name: {name!r}")
    return cleaned


def _format_type_ref(type_ref: dict[str, Any] | None) -> str:
    if not type_ref:
        return "Unknown"
    kind = type_ref.get("kind")
    name = type_ref.get("name")
    of_type = type_ref.get("ofType")
    if kind == "NON_NULL":
        return f"{_format_type_ref(of_type)}!"
    if kind == "LIST":
        return f"[{_format_type_ref(of_type)}]"
    return name or "Unknown"


def _unwrap_named_type(type_ref: dict[str, Any] | None) -> tuple[str | None, str | None]:
    current = type_ref
    while current and current.get("kind") in {"NON_NULL", "LIST"}:
        current = current.get("ofType")
    if not current:
        return None, None
    return current.get("kind"), current.get("name")


def _parse_json_object(raw: str | None, param_name: str) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid {param_name}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"Invalid {param_name}: expected a JSON object.")
    return parsed


def _group_gql_evolution_entities(
    query_fields: list[dict[str, Any]],
    mutation_fields: list[dict[str, Any]],
) -> dict[str, dict[str, str]]:
    """Group standard hrbolek/gql_evolution operations (*Page, *ById, *Insert, *Update, *Delete) by entity."""
    entities: dict[str, dict[str, str]] = {}
    for field in [*query_fields, *mutation_fields]:
        name = field.get("name") or ""
        if name.startswith("_"):
            continue
        for suffix, role in _EVOLUTION_SUFFIXES:
            if name.endswith(suffix) and len(name) > len(suffix):
                entity_key = name[: -len(suffix)]
                entities.setdefault(entity_key, {})[role] = name
                break
    return dict(sorted(entities.items()))


def _select_scalar_fields(type_info: dict[str, Any] | None) -> list[str]:
    """Return scalar/enum field names on an Object/Interface type that require no mandatory arguments."""
    if not type_info:
        return []
    selected: list[str] = []
    for field in type_info.get("fields") or []:
        field_name = field.get("name")
        if not field_name or field_name.startswith("__"):
            continue
        args = field.get("args") or []
        has_required_arg = any(
            (arg.get("type") or {}).get("kind") == "NON_NULL" and arg.get("defaultValue") is None
            for arg in args
        )
        if has_required_arg:
            continue
        kind, _ = _unwrap_named_type(field.get("type"))
        if kind in {"SCALAR", "ENUM"}:
            selected.append(field_name)
    return selected


def _format_operation_summary(field: dict[str, Any]) -> dict[str, Any]:
    args = [
        {
            "name": arg["name"],
            "type": _format_type_ref(arg.get("type")),
            **(
                {"default": arg["defaultValue"]}
                if arg.get("defaultValue") is not None
                else {}
            ),
        }
        for arg in (field.get("args") or [])
    ]
    summary: dict[str, Any] = {
        "name": field["name"],
        "returns": _format_type_ref(field.get("type")),
    }
    if field.get("description"):
        summary["description"] = field["description"]
    if args:
        summary["args"] = args
    return summary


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


async def _execute_raw(
    deps: AgentContext,
    query: str,
    variables: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if deps.executor is None:
        raise RuntimeError("GraphQL executor is not configured (set GQL_ENDPOINT).")
    return await deps.executor(query, variables)


async def _run_gql(
    deps: AgentContext,
    query: str,
    variables: dict[str, Any] | None = None,
    field_name: str | None = None,
) -> str:
    try:
        result = await _execute_raw(deps, query, variables)
    except RuntimeError as exc:
        return str(exc)
    return _format_gql_response(result, field_name=field_name)


async def _introspect_query_field(
    deps: AgentContext,
    field_name: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Look up a root Query field definition via __schema introspection."""
    res = await _execute_raw(deps, _ROOT_OPERATIONS_QUERY)
    if res.get("errors"):
        return None, _format_gql_response(res)
    query_fields = ((res.get("data") or {}).get("__schema") or {}).get("queryType", {}).get("fields") or []
    for field in query_fields:
        if field.get("name") == field_name:
            return field, None
    available = [f["name"] for f in query_fields if not f["name"].startswith("_")]
    return None, f"Query field '{field_name}' not found on connected subgraph. Available queries: {available}"


async def _resolve_selection_fields(
    deps: AgentContext,
    return_type_ref: dict[str, Any] | None,
    explicit_fields: list[str] | None,
) -> tuple[list[str], str | None]:
    return_kind, type_name = _unwrap_named_type(return_type_ref)
    if return_kind in {"SCALAR", "ENUM"}:
        return [], None

    if explicit_fields:
        validated = [_validate_gql_name(f, label="selection field") for f in explicit_fields]
        return validated, None

    if not type_name:
        return ["id"], None

    type_res = await _execute_raw(deps, _DESCRIBE_TYPE_QUERY, {"name": type_name})
    if type_res.get("errors"):
        return [], _format_gql_response(type_res)
    type_info = (type_res.get("data") or {}).get("__type")
    scalar_fields = _select_scalar_fields(type_info)
    return (scalar_fields or ["id"]), None


async def run_list_graphql_operations(
    deps: AgentContext,
    filter_text: str | None = None,
) -> str:
    try:
        res = await _execute_raw(deps, _ROOT_OPERATIONS_QUERY)
    except RuntimeError as exc:
        return str(exc)

    if res.get("errors"):
        return _format_gql_response(res)

    schema_data = (res.get("data") or {}).get("__schema") or {}
    raw_queries = (schema_data.get("queryType") or {}).get("fields") or []
    raw_mutations = (schema_data.get("mutationType") or {}).get("fields") or []

    # Hide Apollo federation internals like _service / _entities from main listing
    queries = [f for f in raw_queries if not f["name"].startswith("_")]
    mutations = [f for f in raw_mutations if not f["name"].startswith("_")]

    if filter_text:
        needle = filter_text.strip().lower()
        queries = [
            f
            for f in queries
            if needle in f["name"].lower() or needle in (f.get("description") or "").lower()
        ]
        mutations = [
            f
            for f in mutations
            if needle in f["name"].lower() or needle in (f.get("description") or "").lower()
        ]

    payload = {
        "subgraph": deps.subgraph_name,
        "entities_detected": _group_gql_evolution_entities(queries, mutations),
        "queries": [_format_operation_summary(f) for f in queries],
        "mutations": [_format_operation_summary(f) for f in mutations],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


async def run_get_subgraph_sdl(
    deps: AgentContext,
    max_chars: int = 20000,
) -> str:
    try:
        res = await _execute_raw(deps, "query SubgraphSDL { _service { sdl } }")
    except RuntimeError as exc:
        return str(exc)

    if res.get("errors"):
        return (
            "Could not fetch `_service { sdl }` (endpoint may not expose Apollo Federation SDL). "
            "Use `list_graphql_operations` and `describe_graphql_type` instead.\n"
            f"{_format_gql_response(res)}"
        )

    sdl = ((res.get("data") or {}).get("_service") or {}).get("sdl")
    if not sdl:
        return "Empty SDL returned by `_service { sdl }`. Use `list_graphql_operations` instead."
    if max_chars > 0 and len(sdl) > max_chars:
        return f"{sdl[:max_chars]}\n... [truncated {len(sdl) - max_chars} chars]"
    return sdl


async def run_describe_graphql_type(
    deps: AgentContext,
    type_name: str,
) -> str:
    try:
        safe_name = _validate_gql_name(type_name, label="type")
        res = await _execute_raw(deps, _DESCRIBE_TYPE_QUERY, {"name": safe_name})
    except (ValueError, RuntimeError) as exc:
        return str(exc)

    if res.get("errors"):
        return _format_gql_response(res)

    type_info = (res.get("data") or {}).get("__type")
    if not type_info:
        return f"GraphQL type '{safe_name}' not found on connected subgraph."

    out: dict[str, Any] = {
        "kind": type_info.get("kind"),
        "name": type_info.get("name"),
    }
    if type_info.get("description"):
        out["description"] = type_info["description"]
    if type_info.get("interfaces"):
        out["interfaces"] = [i["name"] for i in type_info["interfaces"]]
    if type_info.get("fields"):
        out["fields"] = [_format_operation_summary(f) for f in type_info["fields"]]
    if type_info.get("inputFields"):
        out["inputFields"] = [
            {
                "name": f["name"],
                "type": _format_type_ref(f.get("type")),
                **(
                    {"description": f["description"]}
                    if f.get("description")
                    else {}
                ),
                **(
                    {"default": f["defaultValue"]}
                    if f.get("defaultValue") is not None
                    else {}
                ),
            }
            for f in type_info["inputFields"]
        ]
    if type_info.get("possibleTypes"):
        out["possibleTypes"] = [t["name"] for t in type_info["possibleTypes"]]
    if type_info.get("enumValues"):
        out["enumValues"] = [
            {
                "name": e["name"],
                **({"description": e["description"]} if e.get("description") else {}),
            }
            for e in type_info["enumValues"]
        ]

    return json.dumps(out, ensure_ascii=False, indent=2)


async def run_query_entity_page(
    deps: AgentContext,
    page_field: str,
    limit: int = 50,
    skip: int = 0,
    where_json: str | None = None,
    orderby: str | None = None,
    fields: list[str] | None = None,
) -> str:
    try:
        safe_field = _validate_gql_name(page_field, label="query field")
        where_obj = _parse_json_object(where_json, "where_json")
        field_def, err = await _introspect_query_field(deps, safe_field)
        if err or field_def is None:
            return err or f"Could not inspect query field '{safe_field}'."

        selected_fields, sel_err = await _resolve_selection_fields(
            deps,
            field_def.get("type"),
            fields,
        )
        if sel_err:
            return sel_err

        arg_defs = {a["name"]: _format_type_ref(a.get("type")) for a in (field_def.get("args") or [])}
        if where_obj is not None and "where" not in arg_defs:
            return (
                f"Query field '{safe_field}' does not support a 'where' filter argument. "
                f"Supported args: {list(arg_defs.keys())}"
            )
        if orderby is not None and "orderby" not in arg_defs:
            return (
                f"Query field '{safe_field}' does not support an 'orderby' argument. "
                f"Supported args: {list(arg_defs.keys())}"
            )

        var_decls: list[str] = []
        call_args: list[str] = []
        variables: dict[str, Any] = {}

        candidate_values: list[tuple[str, Any]] = [
            ("skip", skip),
            ("limit", limit),
        ]
        if where_obj is not None:
            candidate_values.append(("where", where_obj))
        if orderby is not None:
            candidate_values.append(("orderby", orderby))

        for arg_name, arg_value in candidate_values:
            if arg_name in arg_defs:
                var_decls.append(f"${arg_name}: {arg_defs[arg_name]}")
                call_args.append(f"{arg_name}: ${arg_name}")
                variables[arg_name] = arg_value

        var_part = f"({', '.join(var_decls)})" if var_decls else ""
        arg_part = f"({', '.join(call_args)})" if call_args else ""
        if selected_fields:
            selection = "\n    ".join(selected_fields)
            query = f"query DynamicPage{var_part} {{\n  {safe_field}{arg_part} {{\n    {selection}\n  }}\n}}"
        else:
            query = f"query DynamicPage{var_part} {{\n  {safe_field}{arg_part}\n}}"

        return await _run_gql(deps, query, variables or None, field_name=safe_field)
    except (ValueError, RuntimeError) as exc:
        return str(exc)


async def run_get_entity_by_id(
    deps: AgentContext,
    by_id_field: str,
    id: str,
    fields: list[str] | None = None,
) -> str:
    try:
        safe_field = _validate_gql_name(by_id_field, label="query field")
        field_def, err = await _introspect_query_field(deps, safe_field)
        if err or field_def is None:
            return err or f"Could not inspect query field '{safe_field}'."

        selected_fields, sel_err = await _resolve_selection_fields(
            deps,
            field_def.get("type"),
            fields,
        )
        if sel_err:
            return sel_err

        args = field_def.get("args") or []
        id_arg = next((a for a in args if a["name"] == "id"), args[0] if args else None)
        if id_arg is None:
            return f"Query field '{safe_field}' does not accept an ID argument."

        arg_name = id_arg["name"]
        arg_type = _format_type_ref(id_arg.get("type"))
        if selected_fields:
            selection = "\n    ".join(selected_fields)
            query = (
                f"query DynamicById(${arg_name}: {arg_type}) {{\n"
                f"  {safe_field}({arg_name}: ${arg_name}) {{\n"
                f"    {selection}\n"
                f"  }}\n"
                f"}}"
            )
        else:
            query = (
                f"query DynamicById(${arg_name}: {arg_type}) {{\n"
                f"  {safe_field}({arg_name}: ${arg_name})\n"
                f"}}"
            )
        return await _run_gql(deps, query, {arg_name: id}, field_name=safe_field)
    except (ValueError, RuntimeError) as exc:
        return str(exc)


async def run_execute_graphql_query(
    deps: AgentContext,
    query: str,
    variables_json: str | None = None,
) -> str:
    try:
        variables = _parse_json_object(variables_json, "variables_json")
    except ValueError as exc:
        return str(exc)
    return await _run_gql(deps, query, variables=variables)


async def run_check_subgraph_health(deps: AgentContext) -> str:
    """Ping the subgraph, fetch SDL, and return a structured health report."""
    report: dict[str, Any] = {
        "subgraph": deps.subgraph_name,
        "endpoint": "configured" if deps.executor else "not configured",
    }

    if deps.executor is None:
        report["status"] = "error"
        report["detail"] = "No GQL_ENDPOINT configured."
        return json.dumps(report, indent=2)

    # 1. Ping via introspection
    try:
        res = await _execute_raw(deps, _ROOT_OPERATIONS_QUERY)
    except Exception as exc:
        report["status"] = "unreachable"
        report["detail"] = str(exc)
        return json.dumps(report, indent=2)

    if res.get("errors"):
        report["status"] = "error"
        report["detail"] = res["errors"]
        return json.dumps(report, indent=2)

    schema_data = (res.get("data") or {}).get("__schema") or {}
    query_fields = (schema_data.get("queryType") or {}).get("fields") or []
    mutation_fields = (schema_data.get("mutationType") or {}).get("fields") or []

    public_queries = [f["name"] for f in query_fields if not f["name"].startswith("_")]
    public_mutations = [f["name"] for f in mutation_fields if not f["name"].startswith("_")]
    entities = _group_gql_evolution_entities(query_fields, mutation_fields)

    entity_summary: list[dict[str, Any]] = []
    for entity, ops in entities.items():
        completeness = []
        for op in ("page", "by_id", "insert", "update", "delete"):
            completeness.append("+" if op in ops else "-")
        entity_summary.append({
            "entity": entity,
            "ops": ops,
            "crud": "".join(completeness),
        })

    # 2. Try fetching SDL
    sdl_ok = False
    try:
        sdl_res = await _execute_raw(deps, "query { _service { sdl } }")
        sdl_ok = bool(((sdl_res.get("data") or {}).get("_service") or {}).get("sdl"))
    except Exception:
        pass

    report["status"] = "ok"
    report["federation_sdl"] = "available" if sdl_ok else "unavailable"
    report["query_count"] = len(public_queries)
    report["mutation_count"] = len(public_mutations)
    report["entities_detected"] = len(entity_summary)
    report["entities"] = entity_summary

    return json.dumps(report, ensure_ascii=False, indent=2)


async def _introspect_mutation_field(
    deps: AgentContext,
    field_name: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Look up a root Mutation field definition via __schema introspection."""
    res = await _execute_raw(deps, _ROOT_OPERATIONS_QUERY)
    if res.get("errors"):
        return None, _format_gql_response(res)
    mutation_fields = (
        ((res.get("data") or {}).get("__schema") or {}).get("mutationType") or {}
    ).get("fields") or []
    for field in mutation_fields:
        if field.get("name") == field_name:
            return field, None
    available = [f["name"] for f in mutation_fields if not f["name"].startswith("_")]
    return None, (
        f"Mutation field '{field_name}' not found on connected subgraph. "
        f"Available mutations: {available}"
    )


async def _get_input_type_fields(
    deps: AgentContext,
    type_name: str,
) -> tuple[list[dict[str, Any]], str | None]:
    """Return inputFields of an InputObject type."""
    res = await _execute_raw(deps, _DESCRIBE_TYPE_QUERY, {"name": type_name})
    if res.get("errors"):
        return [], _format_gql_response(res)
    type_info = (res.get("data") or {}).get("__type")
    if not type_info:
        return [], f"GraphQL type '{type_name}' not found."
    return type_info.get("inputFields") or [], None


def _build_union_fragments(
    return_type_ref: dict[str, Any] | None,
    success_fields: list[str],
) -> str:
    """Build inline fragment selection for a mutation union return type."""
    _, union_name = _unwrap_named_type(return_type_ref)
    if not union_name:
        return "\n".join(success_fields) if success_fields else "id"
    # Heuristic: success type does not contain "Error", error type does
    # We'll emit both success fields + standard error fields
    field_sel = "\n    ".join(success_fields) if success_fields else "id\nlastchange"
    return (
        f"__typename\n"
        f"... on {union_name.replace('InsertError', '').replace('UpdateError', '').replace('DeleteError', '')} {{\n"
        f"    {field_sel}\n"
        f"}}\n"
        f"... on {union_name} {{\n"
        f"    msg\n"
        f"    code\n"
        f"    location\n"
        f"}}"
    )


async def run_entity_insert(
    deps: AgentContext,
    insert_field: str,
    input_json: str,
    fields: list[str] | None = None,
) -> str:
    try:
        safe_field = _validate_gql_name(insert_field, label="mutation field")
        input_obj = _parse_json_object(input_json, "input_json")
        if input_obj is None:
            return "input_json must not be empty."

        field_def, err = await _introspect_mutation_field(deps, safe_field)
        if err or field_def is None:
            return err or f"Could not inspect mutation field '{safe_field}'."

        args = field_def.get("args") or []
        # Find the main input argument (first InputObject arg)
        input_arg = next(
            (a for a in args if _unwrap_named_type(a.get("type"))[0] == "INPUT_OBJECT"),
            args[0] if args else None,
        )
        if input_arg is None:
            return f"Mutation '{safe_field}' has no input argument."

        arg_name = input_arg["name"]
        _, input_type_name = _unwrap_named_type(input_arg.get("type"))
        arg_type_str = _format_type_ref(input_arg.get("type"))

        # Introspect return type for field selection
        return_type_ref = field_def.get("type")
        _, union_or_entity = _unwrap_named_type(return_type_ref)

        if fields:
            selected = [_validate_gql_name(f) for f in fields]
        elif union_or_entity:
            type_res = await _execute_raw(deps, _DESCRIBE_TYPE_QUERY, {"name": union_or_entity})
            if type_res.get("errors"):
                selected = ["id", "lastchange"]
            else:
                type_info = (type_res.get("data") or {}).get("__type")
                if type_info and type_info.get("kind") == "UNION":
                    # Get fields from the first non-error possible type
                    possible = type_info.get("possibleTypes") or []
                    success_type = next((t for t in possible if "Error" not in (t.get("name") or "")), None)
                    if success_type:
                        st_res = await _execute_raw(deps, _DESCRIBE_TYPE_QUERY, {"name": success_type["name"]})
                        st_info = (st_res.get("data") or {}).get("__type")
                        selected = _select_scalar_fields(st_info) or ["id", "lastchange"]
                    else:
                        selected = ["id", "lastchange"]
                else:
                    selected = _select_scalar_fields(type_info) or ["id", "lastchange"]
        else:
            selected = ["id", "lastchange"]

        field_sel = "\n    ".join(selected)
        _, union_or_entity_name = _unwrap_named_type(return_type_ref)
        # Try to build union fragments if return type is UNION
        return_kind, _ = _unwrap_named_type(return_type_ref)
        if union_or_entity_name:
            rtype_res = await _execute_raw(deps, _DESCRIBE_TYPE_QUERY, {"name": union_or_entity_name})
            rtype_info = (rtype_res.get("data") or {}).get("__type")
            if rtype_info and rtype_info.get("kind") == "UNION":
                possible = rtype_info.get("possibleTypes") or []
                success_type = next((t for t in possible if "Error" not in (t.get("name") or "")), None)
                error_type = next((t for t in possible if "Error" in (t.get("name") or "")), None)
                fragments = ""
                if success_type:
                    fragments += f"... on {success_type['name']} {{\n    {field_sel}\n  }}\n  "
                if error_type:
                    fragments += f"... on {error_type['name']} {{\n    msg\n    code\n    location\n  }}"
                selection_body = f"__typename\n  {fragments}"
            else:
                selection_body = field_sel
        else:
            selection_body = field_sel

        mutation = (
            f"mutation DynamicInsert(${arg_name}: {arg_type_str}) {{\n"
            f"  {safe_field}({arg_name}: ${arg_name}) {{\n"
            f"    {selection_body}\n"
            f"  }}\n"
            f"}}"
        )
        return await _run_gql(deps, mutation, {arg_name: input_obj}, field_name=safe_field)
    except (ValueError, RuntimeError) as exc:
        return str(exc)


async def run_entity_update(
    deps: AgentContext,
    update_field: str,
    input_json: str,
    fields: list[str] | None = None,
) -> str:
    return await run_entity_insert(deps, update_field, input_json, fields=fields)


async def run_entity_delete(
    deps: AgentContext,
    delete_field: str,
    id: str,
    lastchange: str,
    fields: list[str] | None = None,
) -> str:
    try:
        safe_field = _validate_gql_name(delete_field, label="mutation field")
        field_def, err = await _introspect_mutation_field(deps, safe_field)
        if err or field_def is None:
            return err or f"Could not inspect mutation field '{safe_field}'."

        args = field_def.get("args") or []
        input_arg = next(
            (a for a in args if _unwrap_named_type(a.get("type"))[0] == "INPUT_OBJECT"),
            args[0] if args else None,
        )
        if input_arg is None:
            return f"Mutation '{safe_field}' has no input argument."

        arg_name = input_arg["name"]
        arg_type_str = _format_type_ref(input_arg.get("type"))

        return_type_ref = field_def.get("type")
        _, union_name = _unwrap_named_type(return_type_ref)
        if union_name:
            rtype_res = await _execute_raw(deps, _DESCRIBE_TYPE_QUERY, {"name": union_name})
            rtype_info = (rtype_res.get("data") or {}).get("__type")
            if rtype_info and rtype_info.get("kind") == "UNION":
                possible = rtype_info.get("possibleTypes") or []
                error_type = next((t for t in possible if "Error" in (t.get("name") or "")), None)
                if error_type:
                    selection_body = (
                        f"__typename\n"
                        f"  ... on {error_type['name']} {{\n"
                        f"    msg\n    code\n    location\n"
                        f"  }}"
                    )
                else:
                    selection_body = "__typename"
                mutation = (
                    f"mutation DynamicDelete(${arg_name}: {arg_type_str}) {{\n"
                    f"  {safe_field}({arg_name}: ${arg_name}) {{\n"
                    f"    {selection_body}\n"
                    f"  }}\n"
                    f"}}"
                )
            else:
                mutation = (
                    f"mutation DynamicDelete(${arg_name}: {arg_type_str}) {{\n"
                    f"  {safe_field}({arg_name}: ${arg_name})\n"
                    f"}}"
                )
        else:
            mutation = (
                f"mutation DynamicDelete(${arg_name}: {arg_type_str}) {{\n"
                f"  {safe_field}({arg_name}: ${arg_name})\n"
                f"}}"
            )

        return await _run_gql(
            deps,
            mutation,
            {arg_name: {"id": id, "lastchange": lastchange}},
            field_name=safe_field,
        )
    except (ValueError, RuntimeError) as exc:
        return str(exc)


def create_gql_toolset() -> FunctionToolset[AgentContext]:
    """
    Generic, schema-driven GraphQL toolset designed for any hrbolek/gql_evolution-based subgraph.

    Discovers available queries, mutations, input filters, error unions and entity fields
    dynamically from the connected GraphQL endpoint instead of hardcoding domain models.
    """
    toolset = FunctionToolset[AgentContext]()

    @toolset.tool
    async def check_subgraph_health(ctx: RunContext[AgentContext]) -> str:
        """
        Ping the connected GraphQL subgraph and return a structured health report.

        Checks:
        - Whether the endpoint is reachable via introspection
        - Total query and mutation counts
        - Which gql_evolution entities are detected and their CRUD completeness
          (crud field: +/- for page, by_id, insert, update, delete)
        - Whether the Apollo Federation SDL (_service { sdl }) is available

        Run this first when connecting to a new subgraph or after a server restart.
        """
        return await run_check_subgraph_health(ctx.deps)

    @toolset.tool
    async def list_graphql_operations(
        ctx: RunContext[AgentContext],
        filter_text: str | None = None,
    ) -> str:
        """
        Inspect the connected GraphQL subgraph and list its Query and Mutation operations.

        Automatically groups standard hrbolek/gql_evolution CRUD operations
        (*Page, *ById, *Insert, *Update, *Delete) by entity name so you immediately see
        what domain models the connected project exposes.

        Args:
            filter_text: Optional case-insensitive substring to filter operation names/descriptions.
        """
        return await run_list_graphql_operations(ctx.deps, filter_text=filter_text)

    @toolset.tool
    async def get_subgraph_sdl(
        ctx: RunContext[AgentContext],
        max_chars: int = 20000,
    ) -> str:
        """
        Fetch the Apollo Federation SDL (`_service { sdl }`) from the connected gql_evolution subgraph.

        Returns the full schema definition including types, input filters, error unions,
        field descriptions and `@relation` foreign-key directives.

        Args:
            max_chars: Maximum characters of SDL to return.
        """
        return await run_get_subgraph_sdl(ctx.deps, max_chars=max_chars)

    @toolset.tool
    async def describe_graphql_type(
        ctx: RunContext[AgentContext],
        type_name: str,
    ) -> str:
        """
        Inspect any GraphQL type (Object, Interface, InputObject, Union, or Enum) by exact name.

        Use this to inspect `<Entity>GQLModel`, `<Entity>InputFilter`, `<Entity>InsertGQLModel`,
        `<Entity>UpdateGQLModel`, or mutation union return types (success + error types).

        Args:
            type_name: Exact GraphQL type name (e.g. 'EventGQLModel', 'EventInputFilter').
        """
        return await run_describe_graphql_type(ctx.deps, type_name=type_name)

    @toolset.tool
    async def query_entity_page(
        ctx: RunContext[AgentContext],
        page_field: str,
        limit: int = 50,
        skip: int = 0,
        where_json: str | None = None,
        orderby: str | None = None,
        fields: list[str] | None = None,
    ) -> str:
        """
        Query any gql_evolution `*Page` resolver dynamically (e.g. `eventPage`, `userPage`, `groupPage`).

        Automatically discovers supported arguments (`skip`, `limit`, `where`, `orderby`) and
        all scalar/enum fields on the entity from the live schema when `fields` is omitted.

        Args:
            page_field: Exact root Query page field name discovered via `list_graphql_operations`.
            limit: Maximum number of records to return.
            skip: Number of records to skip (pagination offset).
            where_json: Optional JSON object matching the field's `where` InputFilter type.
            orderby: Optional sort field expression supported by PageResolver.
            fields: Optional list of scalar/enum field names to select; auto-detected if omitted.
        """
        return await run_query_entity_page(
            ctx.deps,
            page_field=page_field,
            limit=limit,
            skip=skip,
            where_json=where_json,
            orderby=orderby,
            fields=fields,
        )

    @toolset.tool
    async def get_entity_by_id(
        ctx: RunContext[AgentContext],
        by_id_field: str,
        id: str,
        fields: list[str] | None = None,
    ) -> str:
        """
        Fetch a single record from any gql_evolution `*ById` resolver dynamically
        (e.g. `eventById`, `userById`, `groupById`).

        Automatically detects the ID argument type (usually `UUID!`) and selects all
        scalar/enum fields on the entity when `fields` is omitted.

        Args:
            by_id_field: Exact root Query by-id field name discovered via `list_graphql_operations`.
            id: Entity UUID string.
            fields: Optional list of scalar/enum field names to select; auto-detected if omitted.
        """
        return await run_get_entity_by_id(
            ctx.deps,
            by_id_field=by_id_field,
            id=id,
            fields=fields,
        )

    @toolset.tool
    async def execute_graphql_query(
        ctx: RunContext[AgentContext],
        query: str,
        variables_json: str | None = None,
    ) -> str:
        """
        Execute an arbitrary GraphQL query (e.g. nested relations) or mutation
        (`*Insert`, `*Update`, `*Delete` with union fragments) against the connected subgraph.

        Tip: Inspect input and union error types first with `describe_graphql_type` or
        `get_subgraph_sdl`. For updates/deletes in gql_evolution, fetch `lastchange` first.

        Args:
            query: Valid GraphQL query or mutation string.
            variables_json: Optional JSON-encoded dictionary of GraphQL variables.
        """
        return await run_execute_graphql_query(
            ctx.deps,
            query=query,
            variables_json=variables_json,
        )

    @toolset.tool
    async def insert_entity(
        ctx: RunContext[AgentContext],
        insert_field: str,
        input_json: str,
        fields: list[str] | None = None,
    ) -> str:
        """
        Create a new entity using any gql_evolution `*Insert` mutation dynamically.

        Introspects the mutation's input type and return union type automatically.
        Returns the created entity's scalar fields (or error details on failure).

        Before calling, use `describe_graphql_type` on the `*InsertGQLModel` input type
        to know which fields are available and required.

        Args:
            insert_field: Exact mutation field name, e.g. 'eventInsert', 'personalDataInsert'.
            input_json: JSON object with the input fields matching the InsertGQLModel type.
            fields: Optional list of scalar fields to return; auto-detected from schema if omitted.
        """
        return await run_entity_insert(
            ctx.deps,
            insert_field=insert_field,
            input_json=input_json,
            fields=fields,
        )

    @toolset.tool
    async def update_entity(
        ctx: RunContext[AgentContext],
        update_field: str,
        input_json: str,
        fields: list[str] | None = None,
    ) -> str:
        """
        Update an existing entity using any gql_evolution `*Update` mutation dynamically.

        input_json must include the entity's `id` and current `lastchange` timestamp
        (optimistic concurrency lock — fetch it first via `get_entity_by_id`).
        Only fields explicitly included in input_json are changed; omitted fields stay unchanged.

        Args:
            update_field: Exact mutation field name, e.g. 'eventUpdate', 'educationUpdate'.
            input_json: JSON object with `id`, `lastchange`, and the fields to update.
            fields: Optional list of scalar fields to return; auto-detected if omitted.
        """
        return await run_entity_update(
            ctx.deps,
            update_field=update_field,
            input_json=input_json,
            fields=fields,
        )

    @toolset.tool
    async def delete_entity(
        ctx: RunContext[AgentContext],
        delete_field: str,
        id: str,
        lastchange: str,
    ) -> str:
        """
        Delete an entity using any gql_evolution `*Delete` mutation dynamically.

        Requires the entity's current `lastchange` timestamp (optimistic concurrency lock).
        Fetch it first via `get_entity_by_id` if you don't have it.
        Returns null on success, or error details on failure.

        Args:
            delete_field: Exact mutation field name, e.g. 'eventDelete', 'educationDelete'.
            id: UUID string of the entity to delete.
            lastchange: Current `lastchange` ISO datetime string of the entity.
        """
        return await run_entity_delete(
            ctx.deps,
            delete_field=delete_field,
            id=id,
            lastchange=lastchange,
        )

    return toolset
