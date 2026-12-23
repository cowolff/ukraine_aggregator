"""Front movement: ground that changed hands, drawn as dated arrows (plans/FRONT_MOVEMENT.md §3).

Two stages:

* ``compute_missing_changes`` diffs each DeepState version against the version before it, once,
  and stores the changed patches (``frontline_changes``) with the direction each grew in. It runs
  on every frontline rebuild, so a new version, a fresh deploy and backfilled history (which
  changes a later version's predecessor) all heal themselves.
* ``movement_layer`` clusters a time window's patches per side into sectors and returns one arrow
  per sector, plus its outline, for ``/api/frontline``.

Per-version rather than "now vs. two weeks ago": a net comparison over a long window cancels
ground that changed hands twice, which hides exactly the counterattacks a reader wants to see.

Only DeepState feeds the arrows. Our red layer is DeepState ∩ ISW plus claim circles, and
comparing it over time would invent movement whenever one source updates or a claim expires.
ISW's map is consulted per sector as a second opinion instead.
"""
from __future__ import annotations

import datetime as dt
import math

from sqlalchemy import select, text

from app import jsonutil
from app.config import settings
from app.extensions import db, log
from app.models import UpstreamGeometry
from app.services.cache import invalidate

MOVE_PROVIDER = "deepstate"
# Metric work happens in ETRS89-LAEA (EPSG:3035): equal-area across Ukraine, so areas are true
# and buffer radii close to it. Bearings are measured on the sphere.
METRIC_SRID = 3035
# How near a patch's outline must run to the old line to count as "grew from here".
EDGE_TOLERANCE_M = 150.0
# A patch whose start and middle are closer than this gives no usable direction.
MIN_ARROW_M = 100.0

DIFF_SQL = f"""
WITH cur AS (SELECT ST_Transform(geom, {METRIC_SRID}) AS g FROM upstream_geometries WHERE id = :cur_id),
prev AS (SELECT ST_Transform(geom, {METRIC_SRID}) AS g FROM upstream_geometries WHERE id = :prev_id),
raw AS (
    SELECT 'ru' AS side, ST_Difference(cur.g, prev.g) AS g FROM cur, prev
    UNION ALL
    SELECT 'ua', ST_Difference(prev.g, cur.g) FROM cur, prev
),
patches AS (
    -- Morphological opening: drops the slivers a redrawn edge leaves behind.
    SELECT side, (ST_Dump(ST_Buffer(ST_Buffer(g, -:open_m), :open_m))).geom AS p FROM raw
),
kept AS (
    SELECT side, p FROM patches WHERE ST_GeometryType(p) = 'ST_Polygon' AND ST_Area(p) >= :min_m2
),
oldline AS (SELECT ST_Boundary(prev.g) AS b FROM prev),
located AS (
    SELECT k.side, k.p, ST_PointOnSurface(k.p) AS anchor, o.b AS line,
           -- The stretch of the old line this patch grew from: where its outline meets the
           -- previous version's boundary. Clipped to the patch first — the full line is huge.
           ST_Intersection(ST_ClipByBox2D(o.b, ST_Expand(Box2D(k.p), :edge_m)),
                           ST_Buffer(k.p, :edge_m)) AS edge
    FROM kept k, oldline o
),
directed AS (
    SELECT side, p, anchor,
           -- A pocket that touches no old line grows from the nearest point of it.
           CASE WHEN ST_IsEmpty(edge) THEN ST_ClosestPoint(line, anchor)
                ELSE ST_Centroid(edge) END AS start
    FROM located
)
INSERT INTO frontline_changes
    (provider, upstream_id, previous_id, side, geom, area_km2, bearing_deg, since, appeared_at)
SELECT :provider, :cur_id, :prev_id, side, ST_Transform(p, 4326), ST_Area(p) / 1e6,
       CASE WHEN ST_Distance(start, anchor) >= :min_arrow_m
            THEN degrees(ST_Azimuth(ST_Transform(start, 4326)::geography,
                                    ST_Transform(anchor, 4326)::geography)) END,
       :since, :appeared_at
FROM directed
"""


def compute_missing_changes(provider: str = MOVE_PROVIDER, limit: int = 50) -> dict:
    """Diff every version whose stored diff is missing or was made against a different
    predecessor. Bookkeeping lives in the version's meta (``changes.against``), so a version
    with no changes is still recorded as done."""
    versions = db.session.execute(
        select(UpstreamGeometry.id, UpstreamGeometry.valid_at, UpstreamGeometry.meta)
        .where(UpstreamGeometry.provider == provider)
        .order_by(UpstreamGeometry.valid_at, UpstreamGeometry.id)
    ).all()
    computed = patches = 0
    previous = None
    for version in versions:
        done = (version.meta or {}).get("changes") or {}
        expected = previous.id if previous is not None else None
        if "against" not in done or done["against"] != expected:
            if computed >= limit:
                break
            patches += _diff(provider, version, previous)
            computed += 1
        previous = version
    if computed:
        invalidate("api:frontline")
        log.info("front movement: diffed %d %s versions, %d patches", computed, provider, patches)
    return {"computed": computed, "patches": patches}


def _diff(provider: str, version, previous) -> int:
    db.session.execute(
        text("DELETE FROM frontline_changes WHERE upstream_id = :id"), {"id": version.id}
    )
    stored = 0
    if previous is not None:
        stored = db.session.execute(
            text(DIFF_SQL),
            {
                "provider": provider,
                "cur_id": version.id,
                "prev_id": previous.id,
                "since": previous.valid_at,
                "appeared_at": version.valid_at,
                "open_m": settings.front_change_open_m,
                "min_m2": settings.front_change_min_km2 * 1e6,
                "edge_m": EDGE_TOLERANCE_M,
                "min_arrow_m": MIN_ARROW_M,
            },
        ).rowcount
    db.session.execute(
        text(
            "UPDATE upstream_geometries "
            "SET meta = meta || jsonb_build_object('changes', CAST(:changes AS jsonb)) "
            "WHERE id = :id"
        ),
        {
            "id": version.id,
            "changes": jsonutil.dumps({
                "against": previous.id if previous is not None else None,
                "patches": stored,
                "computed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            }).decode(),
        },
    )
    db.session.commit()
    return stored


SECTORS_SQL = f"""
WITH w AS (
    SELECT c.*, ST_Transform(c.geom, {METRIC_SRID}) AS m
    FROM frontline_changes c
    WHERE c.provider = :provider AND c.appeared_at > :since AND c.appeared_at <= :until
),
clustered AS (
    SELECT w.*, ST_ClusterDBSCAN(m, eps := :eps_m, minpoints := 1)
                    OVER (PARTITION BY side) AS cid
    FROM w
),
sectors AS (
    SELECT side, ST_Union(geom) AS g, sum(area_km2) AS area_km2, count(*) AS patches,
           min(since) AS since, min(appeared_at) AS first_at, max(appeared_at) AS last_at,
           -- Area-weighted mean direction, as a vector sum (angles do not average linearly).
           sum(area_km2 * sin(radians(bearing_deg))) AS east,
           sum(area_km2 * cos(radians(bearing_deg))) AS north
    FROM clustered GROUP BY side, cid
    HAVING sum(area_km2) >= :min_km2
),
isw AS (
    SELECT geom, valid_at FROM upstream_geometries
    WHERE provider = 'isw' AND valid_at <= :until ORDER BY valid_at DESC LIMIT 1
),
isw_adv AS (
    SELECT geom FROM upstream_geometries
    WHERE provider = 'isw_advances' AND valid_at <= :until ORDER BY valid_at DESC LIMIT 1
)
SELECT s.side, s.area_km2, s.patches, s.since, s.first_at, s.last_at, s.east, s.north,
       ST_X(pt.p) AS lon, ST_Y(pt.p) AS lat,
       ST_AsGeoJSON(ST_SimplifyPreserveTopology(s.g, 0.0003), 5) AS outline,
       (SELECT COALESCE(g.name_en, g.name_uk) FROM gazetteer g
         WHERE g.population >= 500 ORDER BY g.geom <-> pt.p LIMIT 1) AS near,
       isw.valid_at AS isw_valid_at,
       -- Share of the sector ISW shows as Russian-held or advanced into.
       CASE WHEN isw.geom IS NULL THEN NULL ELSE
         ST_Area(ST_Intersection(s.g, ST_MakeValid(ST_Union(
             ST_ClipByBox2D(isw.geom, Box2D(s.g)),
             COALESCE(ST_ClipByBox2D(isw_adv.geom, Box2D(s.g)),
                      ST_GeomFromText('POLYGON EMPTY', 4326)))))::geography)
         / NULLIF(ST_Area(s.g::geography), 0)
       END AS isw_share
FROM sectors s
CROSS JOIN LATERAL (SELECT ST_PointOnSurface(s.g) AS p) pt
LEFT JOIN isw ON true
LEFT JOIN isw_adv ON true
ORDER BY s.last_at DESC
"""


def movement_layer(until: dt.datetime | None = None, provider: str = MOVE_PROVIDER) -> dict:
    """GeoJSON for the map: per sector one ``arrow`` point (when it has a direction) and one
    ``outline`` polygon. The window ends at ``until`` — the frontline instant being shown."""
    until = until or dt.datetime.now(dt.timezone.utc)
    since = until - dt.timedelta(days=settings.front_move_days)
    recent_from = until - dt.timedelta(days=settings.front_move_recent_days)
    rows = db.session.execute(
        text(SECTORS_SQL),
        {
            "provider": provider,
            "since": since,
            "until": until,
            "eps_m": settings.front_move_cluster_km * 1000.0,
            "min_km2": settings.front_move_min_km2,
        },
    ).mappings().all()

    features = []
    for r in rows:
        props = {
            "side": r["side"],
            "area_km2": round(float(r["area_km2"]), 1),
            "patches": int(r["patches"]),
            "since": r["since"].isoformat(),
            "first_at": r["first_at"].isoformat(),
            "last_at": r["last_at"].isoformat(),
            "recent": r["last_at"] > recent_from,
            "near": r["near"],
            "provider": provider,
            **_isw_opinion(r),
        }
        if r["east"] is not None and math.hypot(r["east"], r["north"]) > 1e-9:
            bearing = round(math.degrees(math.atan2(r["east"], r["north"])) % 360, 1)
            features.append({
                "type": "Feature",
                "geometry": {"type": "Point",
                             "coordinates": [round(r["lon"], 5), round(r["lat"], 5)]},
                "properties": {"kind": "arrow", "bearing": bearing, **props},
            })
        features.append({
            "type": "Feature",
            "geometry": jsonutil.loads(r["outline"]),
            "properties": {"kind": "outline", **props},
        })
    return {
        "type": "FeatureCollection",
        "features": features,
        "meta": {
            "provider": provider,
            "days": settings.front_move_days,
            "recent_days": settings.front_move_recent_days,
            "until": until.isoformat(),
            "sectors": len(rows),
        },
    }


# How much of a sector ISW's map must bear out: at least AGREE → 'agrees', at least PARTLY →
# 'partly', less → 'differs'. ISW is often a step behind DeepState and books fresh gains as
# "advanced into" before "controlled", so a hard 50% cut called 43%-covered sectors "different".
ISW_AGREE_SHARE = 0.6
ISW_PARTLY_SHARE = 0.2


def _isw_opinion(row) -> dict:
    """How far ISW's map bears the sector out. ``isw_share`` is the part of the sector ISW shows
    the way the arrow says: Russian-held or advanced into for a Russian advance, neither for a
    Ukrainian one. 'older' when ISW's latest map predates the change — it cannot have an opinion
    yet; 'none' when there is no ISW map at all."""
    isw_at = row["isw_valid_at"]
    if isw_at is None:
        return {"isw": "none", "isw_valid_at": None, "isw_share": None}
    russian = min(max(float(row["isw_share"] or 0.0), 0.0), 1.0)
    share = russian if row["side"] == "ru" else 1.0 - russian
    if isw_at < row["last_at"]:
        opinion = "older"
    elif share >= ISW_AGREE_SHARE:
        opinion = "agrees"
    elif share >= ISW_PARTLY_SHARE:
        opinion = "partly"
    else:
        opinion = "differs"
    return {"isw": opinion, "isw_valid_at": isw_at.isoformat(), "isw_share": round(share, 2)}
