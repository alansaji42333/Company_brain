"""Add content_chunks: searchable content in Postgres via pgvector

Revision ID: 0006_content_chunks
Revises: 0005_drive_oauth_pendings
Create Date: 2026-12-31

Replaces the on-disk ChromaDB store, which the web app and the worker could
not safely share. Content is not copied over: run a sync for each connected
source after upgrading, and `python -m scripts.reindex_skills --apply` to
make already-approved playbooks searchable again.

Needs the pgvector extension to be available on the server (it is on Neon,
Supabase, RDS and the pgvector/pgvector Docker images).
"""
from collections.abc import Sequence

import sqlalchemy as sa
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "0006_content_chunks"
down_revision: str | None = "0005_drive_oauth_pendings"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.create_table(
        "content_chunks",
        sa.Column("collection", sa.String(32), nullable=False),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("org_id", sa.String(), nullable=False),
        sa.Column("doc_id", sa.String(), nullable=False),
        sa.Column("source_type", sa.String(16), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("meta", JSONB(), nullable=False),
        sa.Column("embedding", Vector(384), nullable=False),
        sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("collection", "id"),
    )
    op.create_index("ix_content_chunks_org_doc", "content_chunks", ["collection", "org_id", "doc_id"])
    op.create_index("ix_content_chunks_org_ingested", "content_chunks", ["collection", "org_id", "ingested_at"])


def downgrade() -> None:
    op.drop_index("ix_content_chunks_org_ingested", table_name="content_chunks")
    op.drop_index("ix_content_chunks_org_doc", table_name="content_chunks")
    op.drop_table("content_chunks")
    # The extension stays: other schemas in this database may use it.
