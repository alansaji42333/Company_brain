"""Tests against a REAL Postgres (with pgvector) — no stand-in database.

The rest of the suite swaps the content store for an in-memory double and
Postgres for SQLite. That is fast, but it hid real faults: the double accepted
filters the actual store rejected, and SQLite does not enforce foreign keys.
These tests cover the paths where that happened.

They need a Postgres server on localhost:5432 that `psql` can reach without a
password and that has the pgvector extension available. Without one they are
skipped, unless REQUIRE_POSTGRES=1 (set in CI), which turns that into a failure.
"""
import asyncio
import hashlib
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.test_migrations import _reachable_postgres_url
from tests.test_source_freshness import (
    FakeCollection,
    _fake_connector_loader,
    make_drive_doc,
    run_drive_ingest,
)
from tests.test_ws_chat import _make_token, _mock_stream, _receive_until, _text_chunks

REPO_ROOT = Path(__file__).resolve().parents[1]
ORG = "org_tenant1"
OTHER_ORG = "org_tenant2"


@pytest.fixture(scope="module")
def pg_url():
    """A disposable database, migrated exactly as scripts/entrypoint.sh does."""
    base_url = _reachable_postgres_url()
    if base_url is None:
        if os.getenv("REQUIRE_POSTGRES"):
            pytest.fail("REQUIRE_POSTGRES is set but no Postgres is reachable")
        pytest.skip("no disposable Postgres reachable")
    name = f"cb_store_{os.getpid()}"
    subprocess.run(["createdb", name], check=True, capture_output=True, timeout=30)
    try:
        # The `alembic` COMMAND, not `python -m alembic`: the latter puts the
        # current directory on sys.path and hid that the command could not
        # import app/, which stopped every container at startup.
        command = shutil.which("alembic", path=os.pathsep.join([str(Path(sys.executable).parent), os.environ["PATH"]]))
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["DATABASE_URL"] = f"{base_url}/{name}"
        done = subprocess.run(
            [command, "upgrade", "head"],
            cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=120, check=False,
        )
        assert done.returncode == 0, done.stderr
        yield env["DATABASE_URL"]
    finally:
        subprocess.run(["dropdb", "--if-exists", "--force", name], capture_output=True, timeout=30, check=False)


def _fake_embed(texts):
    """Bag-of-words vectors: texts sharing words are close, others are not."""
    vectors = []
    for t in texts:
        v = [0.0] * 384
        for word in t.lower().split():
            v[int(hashlib.md5(word.encode()).hexdigest(), 16) % 384] += 1.0
        vectors.append(v)
    return vectors


@pytest.fixture
def pg(pg_url, monkeypatch):
    """Point the app at the disposable database, emptied for this test."""
    from app import config, database, vectorstore

    engine = create_async_engine(pg_url, poolclass=NullPool)

    async def _empty():
        async with engine.begin() as conn:
            await conn.execute(text("TRUNCATE organizations, content_chunks CASCADE"))

    asyncio.run(_empty())
    monkeypatch.setattr(config, "DATABASE_URL", pg_url)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(vectorstore, "embed", _fake_embed)
    yield pg_url
    if vectorstore._engine is not None:
        vectorstore._engine.dispose()
        vectorstore._engine = None


def _scalar(url: str, sql: str):
    async def _run():
        engine = create_async_engine(url, poolclass=NullPool)
        async with engine.connect() as conn:
            return (await conn.execute(text(sql))).scalar_one()
    return asyncio.run(_run())


# --- the store itself ------------------------------------------------------

def _exercise(col) -> list:
    """The operations app code performs, with everything they return."""
    seen = []
    metas = [
        {"org_id": org, "doc_id": doc, "chunk_index": i, "source_type": source}
        for org, doc, i, source in [
            ("a", "d1", 0, "drive"), ("a", "d1", 1, "drive"), ("a", "s1", 0, "slack"), ("b", "d1", 0, "drive"),
        ]
    ]
    ids = [f"{m['org_id']}_{m['doc_id']}_{m['chunk_index']}" for m in metas]
    col.upsert(ids=ids, embeddings=[[1.0] * 384] * 4, documents=["one", "two", "three", "four"], metadatas=metas)
    seen.append(col.get(where={"doc_id": "d1", "org_id": "a"}))
    seen.append(col.get(where={"org_id": "a", "source_type": "drive"}, include=["metadatas"]))
    seen.append(col.get(ids=["b_d1_0", "missing"]))
    col.upsert(ids=["a_d1_0"], embeddings=[[1.0] * 384], documents=["ONE"], metadatas=[metas[0]])
    seen.append(col.get(ids=["a_d1_0"]))
    col.delete(ids=["a_d1_1", "missing"])
    seen.append(col.get(where={"org_id": "a"}))
    seen.append(col.count())
    return seen


def test_in_memory_double_behaves_like_the_real_store(pg):
    """Keeps the double used by the hermetic tests honest."""
    from app.vectorstore import PgCollection

    assert _exercise(PgCollection("company_docs")) == _exercise(FakeCollection())


def test_collections_are_separate(pg):
    from app.vectorstore import PgCollection

    meta = {"org_id": "a", "doc_id": "d", "chunk_index": 0}
    PgCollection("company_docs").upsert(["x"], [[1.0] * 384], ["doc"], [meta])
    PgCollection("skill_docs").upsert(["x"], [[1.0] * 384], ["playbook"], [meta])
    assert PgCollection("company_docs").get(ids=["x"])["documents"] == ["doc"]
    assert PgCollection("skill_docs").get(ids=["x"])["documents"] == ["playbook"]


def _chunks(org_id: str, texts: list[str], doc_id: str = "doc", **extra) -> list[dict]:
    return [
        {"org_id": org_id, "doc_id": doc_id, "doc_name": doc_id, "chunk_index": i, "text": t, "source_type": "drive", **extra}
        for i, t in enumerate(texts)
    ]


def test_search_ranks_by_meaning_and_never_crosses_orgs(pg):
    from app import vectorstore

    vectorstore.add_chunks(_chunks(ORG, ["refund policy is thirty days", "office closed friday", "server password rotation"]))
    # A much larger tenant whose chunks all match the question better.
    vectorstore.add_chunks(_chunks(OTHER_ORG, ["what is the refund policy"] + [f"refund policy {i}" for i in range(200)]))

    found = vectorstore.query("what is the refund policy", top_k=3, org_id=ORG)
    assert found[0]["text"] == "refund policy is thirty days"
    assert len(found) == 3, "a small org must still get its full set of results"
    assert {f["metadata"]["org_id"] for f in found} == {ORG}
    assert found[0]["score"] < found[1]["score"]


def test_search_without_an_org_is_refused(pg):
    from app import vectorstore

    with pytest.raises(ValueError, match="org_id"):
        vectorstore.query("anything")


def test_nul_characters_from_pdfs_do_not_fail_the_sync(pg):
    from app import vectorstore

    vectorstore.add_chunks(_chunks(ORG, ["broken\x00 pdf text"], doc_id="pdf", source_url="http://x/\x00"))
    assert vectorstore.query("pdf", org_id=ORG)[0]["text"] == "broken pdf text"


def test_duplicate_ids_in_one_batch_are_an_error(pg):
    from app import vectorstore

    with pytest.raises(ValueError, match="Duplicate chunk ids"):
        vectorstore.add_chunks(_chunks(ORG, ["first"]) + _chunks(ORG, ["second"]))


@pytest.mark.parametrize(("given", "expected"), [
    ("postgresql+asyncpg://u:p%40ss@h/db", "postgresql+psycopg://u:p%40ss@h/db"),
    ("postgresql+asyncpg://u@h/db?ssl=require", "postgresql+psycopg://u@h/db?sslmode=require"),
    ("postgresql+asyncpg://u@h/db?ssl=true&prepared_statement_cache_size=0", "postgresql+psycopg://u@h/db?sslmode=require"),
])
def test_sync_database_url(given, expected):
    from app.vectorstore import sync_database_url

    assert sync_database_url(given).render_as_string(hide_password=False) == expected


def test_sqlite_is_refused_with_a_clear_message():
    from app.vectorstore import sync_database_url

    with pytest.raises(RuntimeError, match="pgvector"):
        sync_database_url("sqlite+aiosqlite:///x.db")


# --- syncing ---------------------------------------------------------------

def test_drive_sync_adds_skips_updates_and_removes(pg, monkeypatch):
    from app import vectorstore

    vectorstore.add_chunks(_chunks(OTHER_ORG, ["untouched"], doc_id="gone"))

    first = run_drive_ingest(monkeypatch, [make_drive_doc("keep", "same"), make_drive_doc("edit", "old"), make_drive_doc("gone", "bye")])
    assert (first["ingested"], first["deleted"]) == (3, 0), first

    second = run_drive_ingest(monkeypatch, [make_drive_doc("keep", "same"), make_drive_doc("edit", "new words")])
    assert (second["ingested"], second["updated"], second["skipped"], second["deleted"]) == (0, 1, 1, 1), second

    assert vectorstore.list_doc_ids(ORG, "drive") == {"keep", "edit"}
    assert vectorstore.query("new words", org_id=ORG)[0]["text"] == "new words"
    assert vectorstore.list_doc_ids(OTHER_ORG, "drive") == {"gone"}


class _FakeSlack:
    """Slack's API for one channel holding three separate conversations."""

    def __init__(self, token=None):
        self.token = token

    def conversations_join(self, channel):
        return {}

    def conversations_info(self, channel):
        return {"channel": {"name": "general"}}

    def conversations_history(self, **kwargs):
        return {"messages": [
            {"ts": "1000.0", "user": "U1", "text": "refund policy is thirty days"},
            {"ts": "9000.0", "user": "U2", "text": "office closed friday"},
            {"ts": "90000.0", "user": "U1", "text": "rotate the server password monthly"},
        ]}

    def users_info(self, user):
        return {"user": {"profile": {"display_name": user}}}

    def chat_getPermalink(self, channel, message_ts):
        return {"permalink": f"https://slack.test/{message_ts}"}


def test_slack_sync_stores_every_conversation_and_can_repeat(pg, monkeypatch):
    from app import slack_ingest, vectorstore, worker

    monkeypatch.setattr(slack_ingest, "WebClient", _FakeSlack)
    monkeypatch.setattr(slack_ingest, "_client_cache", {})
    monkeypatch.setattr(worker, "_load_org_connector", _fake_connector_loader(
        {ORG: {"slack": {"bot_token": "xoxb-fake-store", "channel_ids": ["C1"]}}}
    ))

    first = asyncio.run(worker.ingest_slack({}, user_id="u", org_id=ORG))
    assert (first["chunks_stored"], first["chunks_deleted"]) == (3, 0), first
    second = asyncio.run(worker.ingest_slack({}, user_id="u", org_id=ORG))
    assert (second["chunks_stored"], second["chunks_deleted"]) == (3, 3), second

    assert "thirty days" in vectorstore.query("refund policy", org_id=ORG)[0]["text"]


def test_playbook_generation_reads_only_new_content_on_later_runs(pg, monkeypatch, tmp_path):
    from app import skill_store, skill_synthesis, vectorstore

    monkeypatch.setattr(skill_store, "SKILLS_DIR", str(tmp_path / "skills"))
    monkeypatch.setattr(skill_synthesis, "LAST_SYNTHESIS_FILE", str(tmp_path / "last"))
    batches = []

    def fake_batch(batch):
        batches.append([c["text"] for c in batch])
        return [{"title": f"Playbook {len(batches)}", "summary": "s", "steps": ["x"]}]

    monkeypatch.setattr(skill_synthesis, "_synthesize_batch", fake_batch)

    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    vectorstore.add_chunks(_chunks(ORG, ["old content"], doc_id="old", ingested_at=past))
    assert skill_synthesis.synthesize(ORG)["new_skills"] == 1

    assert skill_synthesis.synthesize(ORG)["batches_processed"] == 0, "nothing new to read"

    vectorstore.add_chunks(_chunks(ORG, ["new content"], doc_id="new"))
    vectorstore.add_chunks(_chunks(OTHER_ORG, ["not theirs"], doc_id="new"))
    assert skill_synthesis.synthesize(ORG)["new_skills"] == 1
    assert batches == [["old content"], ["new content"]]


def test_approved_playbooks_can_be_reindexed(pg, monkeypatch, tmp_path):
    from app import skill_store, vectorstore
    from scripts import reindex_skills

    monkeypatch.setattr(skill_store, "SKILLS_DIR", str(tmp_path))
    monkeypatch.setattr(reindex_skills, "SKILLS_DIR", str(tmp_path))
    approved = skill_store.create_skill(ORG, "Refund steps", "How to refund", ["open billing"], [])
    skill_store.create_skill(ORG, "Unreviewed", "draft", ["x"], [])
    skill_store.approve_skill(ORG, approved)
    vectorstore._get_collection(vectorstore.COLLECTION_SKILLS).delete([skill_store._skill_stored_id(ORG, approved)])

    assert reindex_skills.reindex(apply=False) == 1
    assert vectorstore.query("refund", collection=vectorstore.COLLECTION_SKILLS, org_id=ORG) == []
    assert reindex_skills.reindex(apply=True) == 1
    found = vectorstore.query("refund", collection=vectorstore.COLLECTION_SKILLS, org_id=ORG)
    assert [f["metadata"]["doc_name"] for f in found] == ["Refund steps"]


# --- first login and chat --------------------------------------------------

@pytest.fixture
def client(pg):
    from fastapi.testclient import TestClient

    from app.server import app
    return TestClient(app)


def test_new_users_first_message_is_answered(pg, client, monkeypatch):
    """The browser's exact sequence: load the workspace, then chat."""
    _mock_stream(monkeypatch, [_text_chunks("Hello")])
    token = _make_token("test-secret", "brand-new-user")

    assert client.get("/api/v1/orgs/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    with client.websocket_connect("/ws/chat") as ws:
        ws.send_json({"action": "auth", "token": token})
        ws.send_json({"action": "chat", "message": "hi"})
        assert _receive_until(ws, {"message"})[-1]["answer"] == "Hello"
    assert _scalar(pg, "SELECT count(*) FROM organizations") == 1


def test_simultaneous_first_requests_create_one_workspace(pg):
    from app import database
    from app.orgs import resolve_auth_context

    async def one():
        async with database.async_session() as db:
            return await resolve_auth_context(db, "eager-user", display_name="Eager")

    async def many():
        return await asyncio.gather(*(one() for _ in range(8)))

    contexts = asyncio.run(many())
    assert len({c.org_id for c in contexts}) == 1
    assert {c.role for c in contexts} == {"admin"}
    assert _scalar(pg, "SELECT count(*) FROM memberships") == 1


def test_chat_failure_never_shows_internal_details(pg, client, monkeypatch):
    def explode(*args, **kwargs):
        raise RuntimeError("SELECT secret FROM table [parameters: ('xoxb-123')]")

    monkeypatch.setattr("app.agent.query_both", explode)
    with client.websocket_connect("/ws/chat") as ws:
        ws.send_json({"action": "auth", "token": _make_token("test-secret", "u")})
        ws.send_json({"action": "chat", "message": "hi"})
        event = ws.receive_json()
    assert event == {"type": "error", "detail": "Something went wrong. Please try again."}
