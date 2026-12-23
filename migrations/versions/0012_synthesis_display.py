"""Map placement for synthesized reports (plans/INSIGHT_CONTEXT.md §5).

A published report replaces its members' markers with one marker of its own. `geom` stays the
running centroid (the clustering join radius is measured from it); `display_geom` is where the
map draws the report: the most precisely located member's point. The backfill repeats
`DISPLAY_POINT_SQL` from app/services/synthesis.py, because closed reports are never recomputed.

Revision ID: 0012_synthesis_display
Revises: 0011_attempt_counters
"""
from __future__ import annotations

import geoalchemy2
import sqlalchemy as sa
from alembic import op

revision = "0012_synthesis_display"
down_revision = "0011_attempt_counters"
branch_labels = None
depends_on = None

BACKFILL = """
UPDATE synthesized_reports r
SET display_geom = best.geom,
    display_meta = jsonb_build_object(
        'event_id', best.event_id,
        'precision', CASE WHEN best.coord_source = 'explicit_coords'
                          THEN 'explicit' ELSE 'gazetteer' END,
        'place', best.place,
        'source', best.source_name)
FROM (
    SELECT DISTINCT ON (c.report_id) c.*
    FROM (
        SELECT m.report_id, e.id AS event_id, e.coord_source, e.geom,
               COALESCE(g.name_en, e.place_name_raw) AS place, s.name AS source_name,
               CASE WHEN e.coord_source = 'explicit_coords' THEN 0
                    WHEN e.geo_meta->>'resolution' = 'hinted' THEN 1
                    ELSE 2 END AS precision_rank,
               g.population, s.reliability_tier,
               count(*) OVER (PARTITION BY m.report_id, round(ST_X(e.geom)::numeric, 4),
                                           round(ST_Y(e.geom)::numeric, 4)) AS sharing
        FROM synthesis_members m
        JOIN extracted_events e ON e.id = m.event_id
        JOIN news_items n ON n.id = e.news_item_id
        JOIN sources s ON s.id = n.source_id
        LEFT JOIN gazetteer g ON g.id = e.gazetteer_id
        WHERE e.geom IS NOT NULL AND e.visible AND e.event_type <> 'debunk'
    ) c
    ORDER BY c.report_id, c.precision_rank, c.population NULLS LAST, c.reliability_tier,
             c.sharing DESC, c.event_id
) best
WHERE best.report_id = r.id
"""


def upgrade() -> None:
    op.add_column(
        "synthesized_reports",
        sa.Column("display_geom", geoalchemy2.Geometry("POINT", srid=4326, spatial_index=False)),
    )
    op.add_column(
        "synthesized_reports",
        sa.Column("display_meta", sa.dialects.postgresql.JSONB(), nullable=False,
                  server_default=sa.text("'{}'")),
    )
    op.execute(BACKFILL)


def downgrade() -> None:
    op.drop_column("synthesized_reports", "display_meta")
    op.drop_column("synthesized_reports", "display_geom")
