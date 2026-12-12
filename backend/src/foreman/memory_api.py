"""Read-only HTTP access to shared and task-scoped memory."""

from math import isfinite
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from httpx import HTTPError
from ollama import ResponseError
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue

from foreman.embeddings import EmbeddingUnavailable, MemoryEmbeddings
from foreman.memory import MemoryCursor, SearchMemories, memory_store
from foreman.task_authorization import CurrentUser, require_task_access


router = APIRouter(prefix="/memories")
PageSize = Annotated[int, Field(ge=1, le=50)]


class MemoryItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    content: str
    metadata: JsonValue
    embedding_model: str | None
    created_at: AwareDatetime
    distance: float | None


class MemoryPage(BaseModel):
    items: list[MemoryItem]
    next_cursor: MemoryCursor | None = None
    embedding_model: str | None = None


class MemorySearch(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    query: str = Field(min_length=1, max_length=1000)
    task_id: UUID | None = None
    limit: PageSize = 20


def _database_url(request: Request) -> str:
    database_url = request.app.state.database_url
    if not database_url:
        raise HTTPException(503, "Set DATABASE_URL on the API to browse memories.")
    return database_url


@router.get("")
def list_memories(
    request: Request,
    response: Response,
    owner_id: CurrentUser,
    task_id: UUID | None = None,
    limit: Annotated[PageSize, Query()] = 20,
    before_created_at: AwareDatetime | None = None,
    before_id: UUID | None = None,
) -> MemoryPage:
    if task_id is not None:
        require_task_access(task_id, request, owner_id)
    if (before_created_at is None) != (before_id is None):
        raise HTTPException(422, "Both cursor fields are required to continue browsing.")
    before = (
        MemoryCursor(before_created_at, before_id)
        if before_created_at is not None and before_id is not None
        else None
    )
    matches = memory_store(_database_url(request), SearchMemories(task_id=task_id, limit=limit + 1, before=before))
    page = matches[:limit]
    next_cursor = MemoryCursor(page[-1].created_at, page[-1].id) if len(matches) > limit else None
    response.headers["Cache-Control"] = "no-store"
    return MemoryPage(items=[MemoryItem.model_validate(item) for item in page], next_cursor=next_cursor)


@router.post("/search")
def search_memories(body: MemorySearch, request: Request, response: Response, owner_id: CurrentUser) -> MemoryPage:
    if body.task_id is not None:
        require_task_access(body.task_id, request, owner_id)
    database_url = _database_url(request)
    embeddings: MemoryEmbeddings = request.app.state.memory_embeddings
    try:
        vector = embeddings.embed_query(body.query)
    except (ConnectionError, EmbeddingUnavailable, HTTPError, IndexError, ResponseError) as exc:
        raise HTTPException(503, f"Could not embed the search text using {embeddings.model}.") from exc
    if not vector or not all(isfinite(value) for value in vector):
        raise HTTPException(503, "The embedding provider returned an invalid search vector.")

    matches = memory_store(database_url, SearchMemories(
        task_id=body.task_id,
        embedding=vector,
        embedding_model=embeddings.model,
        limit=body.limit,
    ))
    response.headers["Cache-Control"] = "no-store"
    return MemoryPage(items=[MemoryItem.model_validate(item) for item in matches], embedding_model=embeddings.model)
