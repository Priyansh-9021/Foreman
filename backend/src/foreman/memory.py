"""Persistent, task-scoped memory backed by PostgreSQL and pgvector."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from math import isfinite
from typing import TypeAlias, overload
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from psycopg.rows import class_row
from psycopg.types.json import Jsonb

from foreman.db import _vector_schema


JsonValue: TypeAlias = str | int | float | bool | None | list["JsonValue"] | dict[str, "JsonValue"]

_SAVE = """
    INSERT INTO foreman.memories (id, task_id, content, metadata, embedding, embedding_model)
    VALUES (%s, %s, %s, %s, %s::double precision[], %s)
    ON CONFLICT (id) DO NOTHING
"""

_RECENT = """
    SELECT id, task_id, content, metadata, embedding_model, created_at,
           NULL::double precision AS distance
    FROM foreman.memories
    WHERE ((task_id IS NULL AND %s::uuid IS NULL) OR task_id = %s)
      AND (%s::timestamptz IS NULL OR created_at < %s OR (created_at = %s AND id > %s))
    ORDER BY created_at DESC, id
    LIMIT %s
"""

_NEAREST = sql.SQL("""
    WITH matches AS (
        SELECT id, task_id, content, metadata, embedding_model, created_at,
               CASE WHEN {vector_dims}(embedding) = %s
                    THEN embedding OPERATOR({vector_schema}.<->) %s::double precision[]::{vector_type}
               END AS distance
        FROM foreman.memories
        WHERE ((task_id IS NULL AND %s::uuid IS NULL) OR task_id = %s)
          AND embedding_model = %s
    )
    SELECT * FROM matches
    WHERE distance IS NOT NULL
    ORDER BY distance, created_at DESC, id
    LIMIT %s
""")


@dataclass(frozen=True, slots=True)
class SaveMemory:
    """Save text and optional search data under a stable ID for retries."""

    content: str
    task_id: UUID | None = None
    metadata: JsonValue = field(default_factory=dict)
    embedding: Sequence[float] | None = None
    embedding_model: str | None = None
    memory_id: UUID = field(default_factory=uuid4)


@dataclass(frozen=True, slots=True)
class MemoryCursor:
    created_at: datetime
    id: UUID


@dataclass(frozen=True, slots=True)
class SearchMemories:
    """Read one task's memories, or shared memories when task_id is omitted."""

    task_id: UUID | None = None
    embedding: Sequence[float] | None = None
    embedding_model: str | None = None
    limit: int = 10
    before: MemoryCursor | None = None


@dataclass(frozen=True, slots=True)
class MemoryMatch:
    id: UUID
    task_id: UUID | None
    content: str
    metadata: JsonValue
    embedding_model: str | None
    created_at: datetime
    distance: float | None


@overload
def memory_store(database_url: str, request: SaveMemory) -> UUID: ...


@overload
def memory_store(database_url: str, request: SearchMemories) -> list[MemoryMatch]: ...


def memory_store(
    database_url: str,
    request: SaveMemory | SearchMemories,
) -> UUID | list[MemoryMatch]:
    """Save a memory and return its ID, or retrieve recent or similar memories."""
    embedding = _embedding_values(request.embedding, request.embedding_model)
    if isinstance(request, SearchMemories):
        return _search(database_url, request, embedding)

    with psycopg.connect(database_url) as connection:
        connection.execute(
            _SAVE,
            (
                request.memory_id,
                request.task_id,
                request.content,
                Jsonb(request.metadata),
                embedding,
                request.embedding_model,
            ),
        )
    return request.memory_id


def _embedding_values(
    embedding: Sequence[float] | None,
    model: str | None,
) -> list[float] | None:
    if embedding is None and model is None:
        return None
    if embedding is None or not model or not model.strip():
        raise ValueError("An embedding and a nonempty embedding model must be supplied together.")

    values = [float(value) for value in embedding]
    if not values or not all(isfinite(value) for value in values):
        raise ValueError("An embedding must contain at least one value and every value must be finite.")
    return values


def _search(
    database_url: str, request: SearchMemories, embedding: list[float] | None
) -> list[MemoryMatch]:
    if type(request.limit) is not int or request.limit <= 0:
        raise ValueError("The memory search limit must be a positive integer.")
    if embedding is not None and request.before is not None:
        raise ValueError("A memory cursor is only supported when browsing recent memories.")

    scope = (request.task_id, request.task_id)
    with (
        psycopg.connect(database_url) as connection,
        connection.cursor(row_factory=class_row(MemoryMatch)) as cursor,
    ):
        if embedding is None:
            before = request.before
            timestamp, identifier = (before.created_at, before.id) if before else (None, None)
            return cursor.execute(
                _RECENT, (*scope, timestamp, timestamp, timestamp, identifier, request.limit)
            ).fetchall()

        schema = _vector_schema(connection)
        nearest = _NEAREST.format(
            vector_dims=sql.Identifier(schema, "vector_dims"),
            vector_schema=sql.Identifier(schema),
            vector_type=sql.Identifier(schema, "vector"),
        )
        return cursor.execute(
            nearest, (len(embedding), embedding, *scope, request.embedding_model, request.limit)
        ).fetchall()
