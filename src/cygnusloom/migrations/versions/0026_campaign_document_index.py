"""Store the automatic content index built for each uploaded source document.

A source document is glanced over after upload to summarize what it contains and where its
topics are. The index is JSON on the document row; older documents start empty and are indexed
the next time their campaign is opened by the owner.

Revision ID: 0026_campaign_document_index
Revises: 0025_document_pricing_hybrid
Create Date: 2026-12-23

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0026_campaign_document_index"
down_revision: str | None = "0025_document_pricing_hybrid"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("campaign_document") as batch:
        batch.add_column(
            sa.Column("index_data", sa.Text(), nullable=False, server_default="")
        )


def downgrade() -> None:
    with op.batch_alter_table("campaign_document") as batch:
        batch.drop_column("index_data")
