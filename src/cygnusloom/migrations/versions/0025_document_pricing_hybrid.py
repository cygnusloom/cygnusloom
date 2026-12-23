"""Make uploaded source documents size-aware by default.

The hybrid price charges the greater of the existing reply multiple (three replies by default)
or the character fee (one credit per started 100,000 characters). Rows that still have the old
default flat three-reply price move to hybrid so full rulebooks and bestiaries scale with their
size, while a typical published adventure keeps its old price.

Revision ID: 0025_document_pricing_hybrid
Revises: 0024_campaign_gm_plays_hirelings
Create Date: 2026-11-30

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0025_document_pricing_hybrid"
down_revision: str | None = "0024_campaign_gm_plays_hirelings"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("llm_model") as batch:
        batch.alter_column("document_pricing", server_default="hybrid")
    op.execute(
        sa.text(
            "UPDATE llm_model SET document_pricing = 'hybrid' "
            "WHERE document_pricing = 'turns' AND document_multiple = 3 "
            "AND document_per_100k = 1"
        )
    )


def downgrade() -> None:
    with op.batch_alter_table("llm_model") as batch:
        batch.alter_column("document_pricing", server_default="turns")
    op.execute(
        sa.text("UPDATE llm_model SET document_pricing = 'turns' WHERE document_pricing = 'hybrid'")
    )
