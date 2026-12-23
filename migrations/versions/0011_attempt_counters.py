"""Attempt counters for translation and summaries.

Both stages used to put a failed batch straight back to 'pending' with no counter, and claim
newest-first — so a batch that fails deterministically (a completion truncated at LLM_MAX_TOKENS)
was re-claimed and re-sent every dispatch cycle, forever. These counters give them the same
three-strikes retirement extraction has; 'failed' with attempts >= 3 is terminal.

Revision ID: 0011_attempt_counters
Revises: 0010_synthesis
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011_attempt_counters"
down_revision = "0010_synthesis"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for column in ("translation_attempts", "summary_attempts"):
        op.add_column(
            "news_items",
            sa.Column(column, sa.Integer(), nullable=False, server_default=sa.text("0")),
        )


def downgrade() -> None:
    op.drop_column("news_items", "summary_attempts")
    op.drop_column("news_items", "translation_attempts")
