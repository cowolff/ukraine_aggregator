"""Ground that changed hands between consecutive upstream control maps (plans/FRONT_MOVEMENT.md).

One row per changed patch, computed once per upstream version and dated by it; the map clusters a
time window's patches into movement arrows at request time. Existing DeepState versions are
diffed by the next frontline rebuild (`compute_missing_changes`), not here — the geometry work
belongs to the app, and a migration must not depend on app code.

Revision ID: 0013_frontline_changes
Revises: 0012_synthesis_display
"""
from __future__ import annotations

import geoalchemy2
import sqlalchemy as sa
from alembic import op

revision = "0013_frontline_changes"
down_revision = "0012_synthesis_display"
branch_labels = None
depends_on = None

SIDES = ("ru", "ua")


def upgrade() -> None:
    op.create_table(
        "frontline_changes",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column(
            "upstream_id", sa.BigInteger(),
            sa.ForeignKey("upstream_geometries.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column(
            "previous_id", sa.BigInteger(),
            sa.ForeignKey("upstream_geometries.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("side", sa.Text(), nullable=False),
        sa.Column(
            "geom", geoalchemy2.Geometry("POLYGON", srid=4326, spatial_index=False),
            nullable=False,
        ),
        sa.Column("area_km2", sa.Float(), nullable=False),
        sa.Column("bearing_deg", sa.Float()),
        sa.Column("since", sa.DateTime(timezone=True), nullable=False),
        sa.Column("appeared_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
    )
    op.create_check_constraint("side", "frontline_changes", f"side IN {SIDES!r}")
    op.execute(
        "CREATE INDEX ix_frontline_changes_provider_appeared ON frontline_changes "
        "(provider, appeared_at DESC)"
    )
    op.execute("CREATE INDEX ix_frontline_changes_upstream ON frontline_changes (upstream_id)")
    op.execute("CREATE INDEX ix_frontline_changes_geom ON frontline_changes USING gist (geom)")


def downgrade() -> None:
    op.drop_table("frontline_changes")
