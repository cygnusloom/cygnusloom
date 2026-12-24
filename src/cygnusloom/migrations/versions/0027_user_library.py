"""Add private account libraries, compiled document variants, and campaign snapshots.

A library holds reusable documents, JSON definition packs, and custom rule sets/worlds. Campaigns
copy a chosen custom rule set or world into their row so later library edits or deletion do not
break them, and a campaign document remembers when indexing should cache a library variant.

Revision ID: 0027_user_library
Revises: 0026_campaign_document_index
Create Date: 2026-12-24

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0027_user_library"
down_revision: str | None = "0026_campaign_document_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("campaign") as batch:
        batch.add_column(
            sa.Column("rule_set_bundle", sa.Text(), nullable=False, server_default="")
        )
        batch.add_column(sa.Column("world_bundle", sa.Text(), nullable=False, server_default=""))
    with op.batch_alter_table("campaign_document") as batch:
        batch.add_column(
            sa.Column("library_item_id", sa.Integer(), nullable=False, server_default="0")
        )
    op.create_table(
        "user_library_item",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id"), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False, server_default="definitions"),
        sa.Column("content_id", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("rule_set_id", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("document_kind", sa.String(length=16), nullable=False, server_default=""),
        sa.Column("characters", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("text", sa.Text(), nullable=False, server_default=""),
        sa.Column("sections", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("json_data", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_user_library_item_user_id", "user_library_item", ["user_id"])
    op.create_table(
        "user_library_variant",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "item_id",
            sa.Integer(),
            sa.ForeignKey("user_library_item.id"),
            nullable=False,
        ),
        sa.Column("rule_set_id", sa.String(length=64), nullable=False),
        sa.Column("rule_set_name", sa.String(length=120), nullable=False, server_default=""),
        sa.Column("model", sa.String(length=120), nullable=False, server_default=""),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="ready"),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("index_data", sa.Text(), nullable=False, server_default=""),
        sa.Column("definitions", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("item_id", "rule_set_id"),
    )
    op.create_index("ix_user_library_variant_item_id", "user_library_variant", ["item_id"])


def downgrade() -> None:
    op.drop_index("ix_user_library_variant_item_id", table_name="user_library_variant")
    op.drop_table("user_library_variant")
    op.drop_index("ix_user_library_item_user_id", table_name="user_library_item")
    op.drop_table("user_library_item")
    with op.batch_alter_table("campaign_document") as batch:
        batch.drop_column("library_item_id")
    with op.batch_alter_table("campaign") as batch:
        batch.drop_column("world_bundle")
        batch.drop_column("rule_set_bundle")
