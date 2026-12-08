from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from context import AgentContext

try:
    from pydantic_ai import RunContext
    from pydantic_ai.toolsets import FunctionToolset
except ImportError:  # pragma: no cover - allows testing pure helpers without pydantic_ai
    RunContext = Any  # type: ignore[misc,assignment]
    FunctionToolset = Any  # type: ignore[misc,assignment]

VALID_CATEGORIES = frozenset(
    {
        "architecture",
        "graphql",
        "convention",
        "decision",
        "bugfix",
        "preference",
        "note",
    }
)

VALID_WRITE_SCOPES = frozenset({"subgraph", "global"})
VALID_READ_SCOPES = frozenset({"subgraph", "global", "all"})

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "JWT token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    ),
    ("API secret key (sk-*)", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    (
        "GitHub token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("Bearer authorization token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{20,}\b", re.IGNORECASE)),
    ("Private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)

_FTS_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def detect_secret_in_text(text: str) -> str | None:
    """Return a label if text appears to contain an API key, JWT, or private key."""
    for label, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            return label
    return None


def _normalize_scope_for_write(scope: str, subgraph_name: str) -> str:
    cleaned = scope.strip().lower()
    if cleaned not in VALID_WRITE_SCOPES:
        raise ValueError(
            f"Invalid scope '{scope}'. Expected one of: {', '.join(sorted(VALID_WRITE_SCOPES))}."
        )
    if cleaned == "global":
        return "global"
    return f"subgraph:{subgraph_name}"


def _resolve_read_scopes(scope: str, subgraph_name: str) -> list[str]:
    cleaned = scope.strip().lower()
    if cleaned not in VALID_READ_SCOPES:
        raise ValueError(
            f"Invalid scope '{scope}'. Expected one of: {', '.join(sorted(VALID_READ_SCOPES))}."
        )
    if cleaned == "global":
        return ["global"]
    if cleaned == "subgraph":
        return [f"subgraph:{subgraph_name}"]
    return [f"subgraph:{subgraph_name}", "global"]


def _normalize_category(category: str) -> str:
    cleaned = category.strip().lower()
    if cleaned not in VALID_CATEGORIES:
        raise ValueError(
            f"Invalid category '{category}'. Expected one of: {', '.join(sorted(VALID_CATEGORIES))}."
        )
    return cleaned


def _normalize_key(key: str | None) -> str | None:
    if key is None:
        return None
    cleaned = key.strip()
    if not cleaned:
        return None
    if len(cleaned) > 120:
        raise ValueError("Memory key must be at most 120 characters.")
    return cleaned


def _normalize_tags(tags: list[str] | str | None) -> list[str]:
    if tags is None:
        return []
    raw_items = tags.split(",") if isinstance(tags, str) else tags
    seen: set[str] = set()
    normalized: list[str] = []
    for item in raw_items:
        tag = str(item).strip().lower()
        if tag and tag not in seen:
            seen.add(tag)
            normalized.append(tag)
    return normalized


def _build_fts_queries(query: str) -> tuple[str | None, str | None]:
    """Build safe FTS5 AND / OR queries from free-form text."""
    tokens = _FTS_TOKEN_RE.findall(query)
    if not tokens:
        return None, None
    quoted = [f'"{tok}"*' if len(tok) >= 3 else f'"{tok}"' for tok in tokens[:16]]
    and_query = " AND ".join(quoted)
    or_query = " OR ".join(quoted) if len(quoted) > 1 else None
    return and_query, or_query


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    raw_tags = row["tags"]
    try:
        parsed_tags = json.loads(raw_tags) if raw_tags else []
    except json.JSONDecodeError:
        parsed_tags = []
    return {
        "id": row["id"],
        "scope": row["scope"],
        "key": row["key"],
        "category": row["category"],
        "content": row["content"],
        "tags": parsed_tags,
        "pinned": bool(row["pinned"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_accessed_at": row["last_accessed_at"],
    }


class SQLiteMemoryStore:
    """Thread-safe persistent SQLite + FTS5 long-term memory store for the agent."""

    def __init__(self, db_path: Path | str) -> None:
        self._is_in_memory = str(db_path) == ":memory:"
        self.db_path = Path(db_path) if not self._is_in_memory else Path(":memory:")
        if not self._is_in_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            str(db_path),
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._fts_enabled = False
        self._initialize_schema()

    def _initialize_schema(self) -> None:
        with self._lock:
            if not self._is_in_memory:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope TEXT NOT NULL,
                    key TEXT,
                    category TEXT NOT NULL DEFAULT 'note',
                    content TEXT NOT NULL,
                    tags TEXT NOT NULL DEFAULT '[]',
                    pinned INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_accessed_at TEXT NOT NULL
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_scope_key
                    ON memories(scope, key)
                    WHERE key IS NOT NULL;

                CREATE INDEX IF NOT EXISTS idx_memories_scope_pinned_updated
                    ON memories(scope, pinned DESC, updated_at DESC);
                """
            )
            try:
                self._conn.executescript(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                        key,
                        category,
                        content,
                        tags,
                        content='memories',
                        content_rowid='id',
                        tokenize='unicode61'
                    );

                    CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
                        INSERT INTO memories_fts(rowid, key, category, content, tags)
                        VALUES (new.id, COALESCE(new.key, ''), new.category, new.content, new.tags);
                    END;

                    CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
                        INSERT INTO memories_fts(memories_fts, rowid, key, category, content, tags)
                        VALUES ('delete', old.id, COALESCE(old.key, ''), old.category, old.content, old.tags);
                    END;

                    CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
                        INSERT INTO memories_fts(memories_fts, rowid, key, category, content, tags)
                        VALUES ('delete', old.id, COALESCE(old.key, ''), old.category, old.content, old.tags);
                        INSERT INTO memories_fts(rowid, key, category, content, tags)
                        VALUES (new.id, COALESCE(new.key, ''), new.category, new.content, new.tags);
                    END;
                    """
                )
                self._fts_enabled = True
            except sqlite3.OperationalError:
                self._fts_enabled = False
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def remember(
        self,
        content: str,
        *,
        subgraph_name: str,
        scope: str = "subgraph",
        category: str = "note",
        key: str | None = None,
        tags: list[str] | str | None = None,
        pinned: bool = False,
    ) -> dict[str, Any]:
        cleaned_content = content.strip()
        if not cleaned_content:
            raise ValueError("Memory content must not be empty.")
        if len(cleaned_content) > 8000:
            raise ValueError("Memory content must be at most 8000 characters.")

        secret_hit = detect_secret_in_text(cleaned_content)
        if secret_hit:
            raise ValueError(
                f"Refusing to store sensitive credential ({secret_hit}) in persistent memory."
            )

        norm_key = _normalize_key(key)
        if norm_key:
            key_secret = detect_secret_in_text(norm_key)
            if key_secret:
                raise ValueError(
                    f"Refusing to store sensitive credential ({key_secret}) in memory key."
                )

        resolved_scope = _normalize_scope_for_write(scope, subgraph_name)
        norm_category = _normalize_category(category)
        norm_tags = _normalize_tags(tags)
        tags_json = json.dumps(norm_tags, ensure_ascii=False)
        pinned_int = 1 if pinned else 0
        now = _utc_now_iso()

        with self._lock:
            existing: sqlite3.Row | None = None
            if norm_key is not None:
                existing = self._conn.execute(
                    "SELECT * FROM memories WHERE scope = ? AND key = ?",
                    (resolved_scope, norm_key),
                ).fetchone()

            if existing is not None:
                self._conn.execute(
                    """
                    UPDATE memories
                    SET category = ?, content = ?, tags = ?, pinned = ?,
                        updated_at = ?, last_accessed_at = ?
                    WHERE id = ?
                    """,
                    (
                        norm_category,
                        cleaned_content,
                        tags_json,
                        pinned_int,
                        now,
                        now,
                        existing["id"],
                    ),
                )
                self._conn.commit()
                row = self._conn.execute(
                    "SELECT * FROM memories WHERE id = ?",
                    (existing["id"],),
                ).fetchone()
                return {"action": "updated", "memory": _row_to_dict(row)}

            cursor = self._conn.execute(
                """
                INSERT INTO memories (
                    scope, key, category, content, tags, pinned,
                    created_at, updated_at, last_accessed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    resolved_scope,
                    norm_key,
                    norm_category,
                    cleaned_content,
                    tags_json,
                    pinned_int,
                    now,
                    now,
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM memories WHERE id = ?",
                (cursor.lastrowid,),
            ).fetchone()
            return {"action": "created", "memory": _row_to_dict(row)}

    def _touch_accessed(self, ids: list[int]) -> None:
        if not ids:
            return
        now = _utc_now_iso()
        placeholders = ",".join("?" for _ in ids)
        self._conn.execute(
            f"UPDATE memories SET last_accessed_at = ? WHERE id IN ({placeholders})",
            [now, *ids],
        )
        self._conn.commit()

    def recall(
        self,
        query: str,
        *,
        subgraph_name: str,
        scope: str = "all",
        category: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        cleaned_query = query.strip()
        if not cleaned_query:
            raise ValueError("Recall query must not be empty.")

        scopes = _resolve_read_scopes(scope, subgraph_name)
        norm_category = _normalize_category(category) if category else None
        safe_limit = max(1, min(int(limit), 50))

        scope_placeholders = ",".join("?" for _ in scopes)
        filter_sql = f"m.scope IN ({scope_placeholders})"
        filter_params: list[Any] = list(scopes)
        if norm_category:
            filter_sql += " AND m.category = ?"
            filter_params.append(norm_category)

        with self._lock:
            rows: list[sqlite3.Row] = []

            if self._fts_enabled:
                and_q, or_q = _build_fts_queries(cleaned_query)
                for fts_q in (q for q in (and_q, or_q) if q):
                    try:
                        rows = self._conn.execute(
                            f"""
                            SELECT m.*
                            FROM memories_fts f
                            JOIN memories m ON m.id = f.rowid
                            WHERE memories_fts MATCH ? AND {filter_sql}
                            ORDER BY bm25(memories_fts), m.pinned DESC, m.updated_at DESC
                            LIMIT ?
                            """,
                            [fts_q, *filter_params, safe_limit],
                        ).fetchall()
                    except sqlite3.OperationalError:
                        rows = []
                    if rows:
                        break

            if not rows:
                like_pattern = f"%{cleaned_query.lower()}%"
                rows = self._conn.execute(
                    f"""
                    SELECT m.*
                    FROM memories m
                    WHERE {filter_sql}
                      AND (
                          LOWER(m.content) LIKE ?
                          OR LOWER(COALESCE(m.key, '')) LIKE ?
                          OR LOWER(m.tags) LIKE ?
                      )
                    ORDER BY m.pinned DESC, m.updated_at DESC
                    LIMIT ?
                    """,
                    [*filter_params, like_pattern, like_pattern, like_pattern, safe_limit],
                ).fetchall()

            self._touch_accessed([int(r["id"]) for r in rows])
            return [_row_to_dict(r) for r in rows]

    def list_memories(
        self,
        *,
        subgraph_name: str,
        scope: str = "all",
        category: str | None = None,
        pinned_only: bool = False,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        scopes = _resolve_read_scopes(scope, subgraph_name)
        norm_category = _normalize_category(category) if category else None
        safe_limit = max(1, min(int(limit), 100))

        scope_placeholders = ",".join("?" for _ in scopes)
        where_clauses = [f"scope IN ({scope_placeholders})"]
        params: list[Any] = list(scopes)

        if norm_category:
            where_clauses.append("category = ?")
            params.append(norm_category)
        if pinned_only:
            where_clauses.append("pinned = 1")

        where_sql = " AND ".join(where_clauses)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT *
                FROM memories
                WHERE {where_sql}
                ORDER BY pinned DESC, updated_at DESC
                LIMIT ?
                """,
                [*params, safe_limit],
            ).fetchall()
            return [_row_to_dict(r) for r in rows]

    def get_by_key(
        self,
        key: str,
        *,
        subgraph_name: str,
        scope: str = "global",
    ) -> dict[str, Any] | None:
        norm_key = _normalize_key(key)
        if norm_key is None:
            return None
        resolved_scope = _normalize_scope_for_write(scope, subgraph_name)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM memories WHERE scope = ? AND key = ?",
                (resolved_scope, norm_key),
            ).fetchone()
            return _row_to_dict(row) if row is not None else None

    def forget(
        self,
        identifier: str | int,
        *,
        subgraph_name: str,
        scope: str = "all",
    ) -> dict[str, Any]:
        scopes = _resolve_read_scopes(scope, subgraph_name)
        scope_placeholders = ",".join("?" for _ in scopes)
        raw = str(identifier).strip()
        if not raw:
            raise ValueError("Memory identifier (id or key) must not be empty.")

        with self._lock:
            row: sqlite3.Row | None = None
            if raw.isdigit():
                row = self._conn.execute(
                    f"SELECT * FROM memories WHERE id = ? AND scope IN ({scope_placeholders})",
                    [int(raw), *scopes],
                ).fetchone()

            if row is None:
                row = self._conn.execute(
                    f"""
                    SELECT * FROM memories
                    WHERE key = ? AND scope IN ({scope_placeholders})
                    ORDER BY CASE WHEN scope = ? THEN 0 ELSE 1 END
                    LIMIT 1
                    """,
                    [raw, *scopes, f"subgraph:{subgraph_name}"],
                ).fetchone()

            if row is None:
                return {"deleted": False, "identifier": raw, "message": f"Memory '{raw}' not found."}

            deleted_item = _row_to_dict(row)
            self._conn.execute("DELETE FROM memories WHERE id = ?", (row["id"],))
            self._conn.commit()
            return {"deleted": True, "memory": deleted_item}

    def render_prompt_summary(
        self,
        subgraph_name: str,
        *,
        max_chars: int = 3000,
        max_pinned: int = 15,
        max_recent: int = 10,
    ) -> str:
        """Render a compact Markdown summary of pinned and recent memories for system instructions."""
        if max_chars <= 0:
            return ""

        scopes = [f"subgraph:{subgraph_name}", "global"]
        with self._lock:
            pinned_rows = self._conn.execute(
                """
                SELECT * FROM memories
                WHERE scope IN (?, ?) AND pinned = 1
                ORDER BY CASE WHEN scope = ? THEN 0 ELSE 1 END, updated_at DESC
                LIMIT ?
                """,
                (scopes[0], scopes[1], scopes[0], max_pinned),
            ).fetchall()

            recent_rows = self._conn.execute(
                """
                SELECT * FROM memories
                WHERE scope IN (?, ?) AND pinned = 0
                ORDER BY CASE WHEN scope = ? THEN 0 ELSE 1 END, updated_at DESC
                LIMIT ?
                """,
                (scopes[0], scopes[1], scopes[0], max_recent),
            ).fetchall()

        if not pinned_rows and not recent_rows:
            return ""

        header = (
            f"## Perzistentní paměť (`{subgraph_name}` + `global`)\n"
            "Řiď se těmito zkušenostmi a při řešení problémů hledej přes memory_recall; nové příčiny chyb a řešení ukládej přes memory_remember (při rozporu s živým kódem záznam aktualizuj nebo smaž).\n"
        )

        lines: list[str] = [header]
        used_chars = len(header)

        def _append_section(title: str, rows: list[sqlite3.Row]) -> None:
            nonlocal used_chars
            if not rows:
                return
            section_header = f"\n### {title}\n"
            if used_chars + len(section_header) >= max_chars:
                return
            lines.append(section_header)
            used_chars += len(section_header)

            for row in rows:
                key_part = f", key={row['key']}" if row["key"] else ""
                scope_label = "global" if row["scope"] == "global" else "subgraph"
                content_single_line = " ".join(str(row["content"]).split())
                entry = (
                    f"- [id={row['id']}{key_part}, {scope_label}, {row['category']}] "
                    f"{content_single_line}\n"
                )
                if used_chars + len(entry) > max_chars:
                    remaining = max_chars - used_chars - 4
                    if remaining > 20:
                        lines.append(entry[:remaining].rstrip() + "...\n")
                        used_chars = max_chars
                    break
                lines.append(entry)
                used_chars += len(entry)

        _append_section("Připnuté", pinned_rows)
        _append_section("Nedávné", recent_rows)

        rendered = "".join(lines).strip()
        if len(rendered) > max_chars:
            return rendered[: max(0, max_chars - 3)].rstrip() + "..."
        return rendered


def _require_store(deps: AgentContext) -> SQLiteMemoryStore:
    store = getattr(deps, "memory_store", None)
    if store is None:
        raise RuntimeError("Persistent memory store is not enabled.")
    return store


async def run_memory_remember(
    deps: AgentContext,
    content: str,
    category: str = "note",
    key: str | None = None,
    tags: list[str] | None = None,
    scope: str = "subgraph",
    pinned: bool = False,
) -> str:
    try:
        store = _require_store(deps)
        result = await asyncio.to_thread(
            store.remember,
            content,
            subgraph_name=deps.subgraph_name,
            scope=scope,
            category=category,
            key=key,
            tags=tags,
            pinned=pinned,
        )
        return json.dumps(result, ensure_ascii=False, indent=2)
    except (ValueError, RuntimeError, sqlite3.Error) as exc:
        return f"Memory error: {exc}"


async def run_memory_recall(
    deps: AgentContext,
    query: str,
    scope: str = "all",
    category: str | None = None,
    limit: int = 10,
) -> str:
    try:
        store = _require_store(deps)
        matches = await asyncio.to_thread(
            store.recall,
            query,
            subgraph_name=deps.subgraph_name,
            scope=scope,
            category=category,
            limit=limit,
        )
        if not matches:
            return f"No memories found matching '{query}'."
        return json.dumps(matches, ensure_ascii=False, indent=2)
    except (ValueError, RuntimeError, sqlite3.Error) as exc:
        return f"Memory error: {exc}"


async def run_memory_list(
    deps: AgentContext,
    scope: str = "all",
    category: str | None = None,
    pinned_only: bool = False,
    limit: int = 20,
) -> str:
    try:
        store = _require_store(deps)
        items = await asyncio.to_thread(
            store.list_memories,
            subgraph_name=deps.subgraph_name,
            scope=scope,
            category=category,
            pinned_only=pinned_only,
            limit=limit,
        )
        if not items:
            return "No memories stored for the requested filter."
        return json.dumps(items, ensure_ascii=False, indent=2)
    except (ValueError, RuntimeError, sqlite3.Error) as exc:
        return f"Memory error: {exc}"


async def run_memory_forget(
    deps: AgentContext,
    identifier: str,
    scope: str = "all",
) -> str:
    try:
        store = _require_store(deps)
        result = await asyncio.to_thread(
            store.forget,
            identifier,
            subgraph_name=deps.subgraph_name,
            scope=scope,
        )
        return json.dumps(result, ensure_ascii=False, indent=2)
    except (ValueError, RuntimeError, sqlite3.Error) as exc:
        return f"Memory error: {exc}"


def create_memory_toolset(allow_write: bool = True) -> FunctionToolset[AgentContext]:
    """Tools for reading and (optionally) managing persistent SQLite long-term memory."""
    toolset = FunctionToolset[AgentContext]()

    @toolset.tool
    async def memory_recall(
        ctx: RunContext[AgentContext],
        query: str,
        scope: str = "all",
        category: str | None = None,
        limit: int = 10,
    ) -> str:
        """
        Search persistent long-term memory using full-text search (SQLite FTS5).

        Args:
            query: Keywords or phrase to search for across stored memories.
            scope: Memory scope to search: 'all' (current subgraph + global), 'subgraph', or 'global'.
            category: Optional filter ('architecture', 'graphql', 'convention', 'decision', 'bugfix', 'preference', 'note').
            limit: Maximum number of matching memories to return (1-50).
        """
        return await run_memory_recall(
            ctx.deps,
            query=query,
            scope=scope,
            category=category,
            limit=limit,
        )

    @toolset.tool
    async def memory_list(
        ctx: RunContext[AgentContext],
        scope: str = "all",
        category: str | None = None,
        pinned_only: bool = False,
        limit: int = 20,
    ) -> str:
        """
        List stored long-term memories ordered by pinned status and last update time.

        Args:
            scope: Memory scope to inspect: 'all' (current subgraph + global), 'subgraph', or 'global'.
            category: Optional category filter.
            pinned_only: If True, list only pinned core memories.
            limit: Maximum number of memories to return (1-100).
        """
        return await run_memory_list(
            ctx.deps,
            scope=scope,
            category=category,
            pinned_only=pinned_only,
            limit=limit,
        )

    if allow_write:

        @toolset.tool
        async def memory_remember(
            ctx: RunContext[AgentContext],
            content: str,
            category: str = "note",
            key: str | None = None,
            tags: list[str] | None = None,
            scope: str = "subgraph",
            pinned: bool = False,
        ) -> str:
            """
            Save or update a durable fact, convention, decision, or user preference in persistent SQLite memory.

            Never store secrets, JWTs, API keys, passwords, or volatile `lastchange` timestamps.
            If `key` is provided and already exists in the same scope, the existing memory is updated (upsert).

            Args:
                content: Concise factual note to remember.
                category: One of 'architecture', 'graphql', 'convention', 'decision', 'bugfix', 'preference', 'note'.
                key: Optional stable identifier for upsert updates (e.g. 'graphql.auth_notes', 'user.language').
                tags: Optional list of short lowercase tags for easier search.
                scope: 'subgraph' (tied to the active subgraph) or 'global' (shared across all projects).
                pinned: If True, automatically include this memory in future system instructions.
            """
            return await run_memory_remember(
                ctx.deps,
                content=content,
                category=category,
                key=key,
                tags=tags,
                scope=scope,
                pinned=pinned,
            )

        @toolset.tool
        async def memory_forget(
            ctx: RunContext[AgentContext],
            identifier: str,
            scope: str = "all",
        ) -> str:
            """
            Delete an outdated or incorrect memory entry by its numeric ID or unique key.

            Args:
                identifier: Numeric memory ID (e.g. '42') or exact memory key (e.g. 'graphql.auth_notes').
                scope: Scope to search when deleting: 'all', 'subgraph', or 'global'.
            """
            return await run_memory_forget(
                ctx.deps,
                identifier=identifier,
                scope=scope,
            )

    return toolset
