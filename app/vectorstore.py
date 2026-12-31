"""Searchable content store, kept in Postgres (pgvector).

The web app and the background worker are separate processes. They used to
open the same on-disk ChromaDB files, and the web app's copy went stale (and
then errored) as soon as the worker wrote. Postgres is shared by design, so a
finished sync is visible to chat immediately.

Everything goes through `_get_collection(name)`, which returns a small object
with get / search / upsert / delete / count. Filters are plain
``{"org_id": ..., "doc_id": ...}`` dicts whose conditions are ANDed.
tests/test_postgres_store.py runs the in-memory test double and this
implementation through the same checks, so the two cannot drift apart.
"""
from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable
from datetime import datetime, timezone

from sqlalchemy import create_engine, delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import URL, Engine, make_url

from app import config
from app.config import COLLECTION_NAME, COLLECTION_SKILLS, TOP_K_RETRIEVAL, TOP_K_SKILLS
from app.database import ContentChunk
from app.embeddings import embed

logger = logging.getLogger(__name__)

# Metadata keys that are real columns and may be used in a `where` filter.
_FILTERABLE = {
    "org_id": ContentChunk.org_id,
    "doc_id": ContentChunk.doc_id,
    "source_type": ContentChunk.source_type,
}

# Query-string options understood by asyncpg but rejected by psycopg.
_ASYNCPG_ONLY = {
    "ssl", "command_timeout", "statement_cache_size",
    "prepared_statement_cache_size", "prepared_statement_name_func",
}

_engine: Engine | None = None
_engine_url: str | None = None


def sync_database_url(url: str) -> URL:
    """DATABASE_URL (asyncpg) rewritten for the synchronous psycopg driver.

    Ingestion, embedding and retrieval are synchronous code, so they need a
    synchronous driver pointed at the same database.
    """
    parsed = make_url(url)
    if parsed.get_backend_name() != "postgresql":
        raise RuntimeError(
            "Content search needs PostgreSQL with the pgvector extension; "
            f"DATABASE_URL points at {parsed.get_backend_name()!r}"
        )
    query = {k: v for k, v in parsed.query.items() if k not in _ASYNCPG_ONLY}
    ssl = parsed.query.get("ssl")
    if ssl and "sslmode" not in query:
        query["sslmode"] = "require" if str(ssl).lower() == "true" else ssl
    return parsed.set(drivername="postgresql+psycopg", query=query)


def _get_engine() -> Engine:
    global _engine, _engine_url
    if _engine is None or _engine_url != config.DATABASE_URL:
        _engine = create_engine(
            sync_database_url(config.DATABASE_URL),
            pool_size=5,
            max_overflow=5,
            pool_pre_ping=True,
            pool_recycle=3600,
            # Named prepared statements break behind transaction-mode
            # poolers (e.g. PgBouncer), so never create them.
            connect_args={"prepare_threshold": None},
        )
        _engine_url = config.DATABASE_URL
    return _engine


def _clean(value):
    """Postgres text and JSON cannot hold NUL characters, which PDF text
    extraction does produce. Drop them rather than failing the whole sync."""
    return value.replace("\x00", "") if isinstance(value, str) else value


def _parse_time(value) -> datetime:
    if isinstance(value, str) and value:
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        return datetime.now(timezone.utc)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class PgCollection:
    """One named collection of embedded chunks in the content_chunks table."""

    def __init__(self, name: str):
        self.name = name

    def _conditions(self, ids: Iterable[str] | None = None, where: dict | None = None,
                    ingested_after: datetime | None = None) -> list:
        conditions = [ContentChunk.collection == self.name]
        if ids is not None:
            conditions.append(ContentChunk.id.in_(list(ids)))
        for key, value in (where or {}).items():
            if key not in _FILTERABLE:
                raise ValueError(f"Cannot filter content by {key!r} (allowed: {sorted(_FILTERABLE)})")
            conditions.append(_FILTERABLE[key] == value)
        if ingested_after is not None:
            conditions.append(ContentChunk.ingested_at > ingested_after)
        return conditions

    def get(self, ids=None, where=None, include=None, ingested_after: datetime | None = None) -> dict:
        """Matching chunks in document order. `include` is accepted for
        readability at call sites; ids, documents and metadatas always come back."""
        stmt = (
            select(ContentChunk.id, ContentChunk.text, ContentChunk.meta)
            .where(*self._conditions(ids, where, ingested_after))
            .order_by(ContentChunk.doc_id, ContentChunk.chunk_index)
        )
        with _get_engine().connect() as conn:
            rows = conn.execute(stmt).all()
        return {
            "ids": [r.id for r in rows],
            "documents": [r.text for r in rows],
            "metadatas": [r.meta for r in rows],
        }

    def search(self, embedding: list[float], limit: int, where: dict | None = None) -> list[dict]:
        """Closest chunks first (`score` is cosine distance, lower is closer).

        This is an exact scan of one organization's chunks, found through the
        (collection, org_id) index. An approximate index (HNSW) would filter by
        organization only AFTER picking neighbours, so a small organization
        could get too few results. Revisit if one org passes ~100k chunks.
        """
        distance = ContentChunk.embedding.cosine_distance(embedding).label("distance")
        stmt = (
            select(ContentChunk.id, ContentChunk.text, ContentChunk.meta, distance)
            .where(*self._conditions(where=where))
            .order_by(distance, ContentChunk.id)
            .limit(limit)
        )
        with _get_engine().connect() as conn:
            rows = conn.execute(stmt).all()
        return [{"id": r.id, "text": r.text, "metadata": r.meta, "score": float(r.distance)} for r in rows]

    def upsert(self, ids, embeddings, documents, metadatas) -> None:
        rows = []
        for chunk_id, embedding, document, metadata in zip(ids, embeddings, documents, metadatas, strict=True):
            meta = {k: _clean(v) for k, v in metadata.items()}
            rows.append({
                "collection": self.name,
                "id": chunk_id,
                "org_id": meta.get("org_id") or "",
                "doc_id": meta["doc_id"],
                "source_type": meta.get("source_type") or "",
                "chunk_index": meta.get("chunk_index") or 0,
                "text": _clean(document),
                "meta": meta,
                "embedding": embedding,
                "ingested_at": _parse_time(meta.get("ingested_at")),
            })
        if not rows:
            return
        stmt = pg_insert(ContentChunk)
        stmt = stmt.on_conflict_do_update(
            index_elements=[ContentChunk.collection, ContentChunk.id],
            set_={c: stmt.excluded[c] for c in rows[0] if c not in ("collection", "id")},
        )
        with _get_engine().begin() as conn:
            conn.execute(stmt, rows)

    def delete(self, ids) -> None:
        with _get_engine().begin() as conn:
            conn.execute(delete(ContentChunk).where(*self._conditions(ids=ids)))

    def count(self) -> int:
        with _get_engine().connect() as conn:
            return int(conn.execute(
                select(func.count()).select_from(ContentChunk).where(*self._conditions())
            ).scalar_one())


def _get_collection(name: str = COLLECTION_NAME) -> PgCollection:
    return PgCollection(name)


def stored_chunk_id(org_id: str, doc_id: str, chunk_index: int) -> str:
    """The stored id for a chunk in `org_id` with this doc/index.

    This is the SINGLE derivation of stored vector ids — add_chunks uses it
    (via _chunk_id), and any code deleting/appending vectors for a specific
    chunk must build its id here rather than string-formatting it locally.
    """
    return f"{org_id}_{doc_id}_{chunk_index}"


def _chunk_id(c: dict) -> str:
    org_id = c.get("org_id", "") or ""
    if org_id:
        return stored_chunk_id(org_id, c["doc_id"], c["chunk_index"])
    user_id = c.get("user_id", "")
    return stored_chunk_id(user_id, c["doc_id"], c["chunk_index"])


def add_chunks(chunks: list[dict], collection: str = COLLECTION_NAME):
    col = _get_collection(collection)
    if not chunks:
        return

    ids = [_chunk_id(c) for c in chunks]
    # Two chunks with one id would silently overwrite each other, losing
    # content. That is always a caller bug, so fail loudly.
    duplicates = [i for i, n in Counter(ids).items() if n > 1]
    if duplicates:
        raise ValueError(f"Duplicate chunk ids in one batch: {duplicates[:5]}")

    texts = [c["text"] for c in chunks]
    metadatas = [
        {k: v for k, v in c.items() if k != "text"}
        for c in chunks
    ]

    logger.info("Embedding %d chunk(s) into %s...", len(chunks), collection)
    embeddings = embed(texts)

    col.upsert(
        ids=ids,
        embeddings=embeddings,
        documents=texts,
        metadatas=metadatas,
    )
    logger.info("Stored %d chunk(s) in %s", len(chunks), collection)


def query(question: str, top_k: int | None = None, collection: str = COLLECTION_NAME, org_id: str | None = None) -> list[dict]:
    if not org_id:
        # Without an org this would search every customer's content.
        raise ValueError("org_id is required to search content")
    [question_embedding] = embed([question])
    # TODO(per-document ACL): this is a coarse org-level filter. A later
    # step should add per-document ACL filtering (e.g. doc_id allow-lists
    # per user/group) on top of the org scope.
    return _get_collection(collection).search(
        question_embedding, limit=top_k or TOP_K_RETRIEVAL, where={"org_id": org_id},
    )


def query_both(question: str, top_k: int | None = None, org_id: str | None = None, user_id: str | None = None) -> dict:
    """Retrieve across raw docs and approved playbooks, scoped to an org.

    `user_id` is accepted for future provenance/ACL use and is not part of the
    filter today.
    """
    k = top_k or TOP_K_RETRIEVAL
    raw_chunks = query(question, top_k=k, collection=COLLECTION_NAME, org_id=org_id)
    skill_chunks = query(question, top_k=TOP_K_SKILLS, collection=COLLECTION_SKILLS, org_id=org_id)
    return {"raw": raw_chunks, "skills": skill_chunks}


def list_chunks(org_id: str, ingested_after: datetime | None = None, collection: str = COLLECTION_NAME) -> list[dict]:
    """All of an org's chunks, optionally only those stored after a moment."""
    result = _get_collection(collection).get(where={"org_id": org_id}, ingested_after=ingested_after)
    return [
        {"id": i, "text": text, "metadata": meta}
        for i, text, meta in zip(result["ids"], result["documents"], result["metadatas"], strict=True)
    ]


def delete_by_doc_id(doc_id: str, org_id: str, collection: str = COLLECTION_NAME) -> int:
    """Delete ALL stored chunks of one logical document in one org.

    The number of chunks a document has is unknown by design (chunking is
    content-dependent), so this matches the stored metadata via a `where`
    filter rather than enumerating chunk indexes. Returns the number of
    chunks deleted.
    """
    col = _get_collection(collection)
    result = col.get(where={"doc_id": doc_id, "org_id": org_id})
    ids = list(result.get("ids") or [])
    if ids:
        col.delete(ids=ids)
        logger.info("Deleted %d chunk(s) of doc %s (org %s) from %s", len(ids), doc_id, org_id, collection)
    return len(ids)


def get_doc_chunk_metadatas(doc_id: str, org_id: str, collection: str = COLLECTION_NAME) -> list[dict]:
    """Stored metadatas for all chunks of one logical document in one org.

    Used for change detection: callers compare metadata (e.g. content_hash)
    against the freshly extracted document before re-embedding.
    """
    col = _get_collection(collection)
    result = col.get(where={"doc_id": doc_id, "org_id": org_id}, include=["metadatas"])
    return list(result.get("metadatas") or [])


def list_doc_ids(org_id: str, source_type: str, collection: str = COLLECTION_NAME) -> set[str]:
    """Distinct doc_ids stored for one org and source_type.

    Used for the source-freshness deletion sweep ("what is stored but no
    longer exists in the source"). Prototype scale: this fetches every chunk
    metadata for the org and dedupes in Python — fine up to tens of thousands
    of chunks; move dedupe server-side (aggregate query / doc registry table)
    if orgs outgrow that.
    """
    col = _get_collection(collection)
    result = col.get(where={"org_id": org_id, "source_type": source_type}, include=["metadatas"])
    metadatas = result.get("metadatas") or []
    return {m.get("doc_id") for m in metadatas if m and m.get("doc_id")}


def delete_by_ids(ids: list[str], collection: str = COLLECTION_NAME):
    col = _get_collection(collection)
    existing = col.get(ids=ids)
    if existing["ids"]:
        col.delete(ids=existing["ids"])
        logger.info("Deleted %d document(s) from %s", len(existing["ids"]), collection)
