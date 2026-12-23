#!/usr/bin/env python
"""Re-run gazetteer placement over existing events with the context-aware matcher.

Placement used to settle same-named settlements by population alone, which put front events on
whichever namesake sorted first — a General Staff report of an attack towards the Тернове 9 km
from the line landed on a Тернове 52 km into the occupied rear. The matcher now weighs the front
line and the places named alongside (app/services/geocode.py: place_events); this applies it to
what is already in the database.

    python scripts/regeocode.py            # dry run: report what would move
    python scripts/regeocode.py --apply    # write it

Touches gazetteer placements only: explicit coordinates and manual (admin) placements are never
changed, events the extractor put outside Ukraine are skipped, and a placed event the new matcher
cannot resolve keeps its current point. Unplaced events that now resolve get placed. A pending
frontline claim follows its evidence when every supporting event lands on the same settlement;
otherwise it stays put and expires as usual.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select, text

from app import create_app
from app.extensions import db
from app.models import ExtractedEvent
from app.services.audit import audit
from app.services.cache import invalidate, mark_frontline_dirty
from app.services.geocode import FrontLine, geo_meta, great_circle_km, place_events

ITEMS_PER_CHUNK = 200

CANDIDATES_SQL = """
    SELECT e.id, e.news_item_id, e.place_name_raw, e.gazetteer_id,
           ST_Y(e.geom) AS lat, ST_X(e.geom) AS lon, g.oblast
    FROM extracted_events e
    LEFT JOIN gazetteer g ON g.id = e.gazetteer_id
    WHERE e.place_name_raw IS NOT NULL
      AND COALESCE(e.llm_raw->>'country', 'ua') = 'ua'
      AND (
        (e.coord_source = 'gazetteer_match'
         AND COALESCE(e.geo_meta->>'resolution', '') <> 'manual')
        OR (e.geom IS NULL AND e.gazetteer_id IS NULL)
      )
    ORDER BY e.news_item_id, e.id
"""

# Pending claims with active support from a given set of events, and all of their support.
CLAIM_SUPPORT_SQL = text(
    """
    SELECT c.id AS claim_id, c.gazetteer_id AS claim_gid, e.id AS event_id, e.gazetteer_id
    FROM frontline_claims c
    JOIN evidence_links l ON l.claim_id = c.id AND l.active AND l.role = 'support'
    JOIN extracted_events e ON e.id = l.event_id
    WHERE c.status = 'pending'
      AND c.id IN (SELECT claim_id FROM evidence_links WHERE event_id = ANY(:ids))
    """
)

RELOCATE_CLAIM_SQL = text(
    "UPDATE frontline_claims SET geom = g.geom, gazetteer_id = g.id, updated_at = now() "
    "FROM gazetteer g WHERE frontline_claims.id = :cid AND g.id = :gid"
)

UPDATE_SQL = text(
    "UPDATE extracted_events SET geom = ST_SetSRID(ST_MakePoint(:lon, :lat), 4326), "
    "gazetteer_id = :gid, coord_source = 'gazetteer_match', "
    "geo_meta = CAST(:meta AS jsonb) WHERE id = :eid"
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    parser.add_argument("--show", type=int, default=25, help="largest moves to list")
    parser.add_argument("--dump", metavar="FILE", help="write every move as JSON, for review")
    args = parser.parse_args()
    logging.getLogger().setLevel(logging.WARNING)

    app = create_app()
    with app.app_context():
        rows = db.session.execute(text(CANDIDATES_SQL)).all()
        current = {r.id: r for r in rows}
        by_item: dict[int, list[int]] = {}
        for r in rows:
            by_item.setdefault(r.news_item_id, []).append(r.id)
        item_ids = list(by_item)
        print(f"{len(rows)} events across {len(item_ids)} items to re-examine")

        front = FrontLine()
        stats: Counter = Counter()
        moves: list[dict] = []
        for start in range(0, len(item_ids), ITEMS_PER_CHUNK):
            chunk = item_ids[start:start + ITEMS_PER_CHUNK]
            event_ids = [i for item_id in chunk for i in by_item[item_id]]
            events = (
                db.session.execute(select(ExtractedEvent).where(ExtractedEvent.id.in_(event_ids)))
                .scalars()
                .all()
            )
            matches = place_events(events, front)
            for event in events:
                old = current[event.id]
                match = matches.get(event.id)
                if match is None or match.ambiguous:
                    stats["kept_unresolved" if old.gazetteer_id else "still_unplaced"] += 1
                    continue
                if match.gazetteer_id == old.gazetteer_id:
                    stats["unchanged"] += 1
                    continue
                hint = (event.llm_raw or {}).get("oblast")
                if old.gazetteer_id is None:
                    stats["newly_placed"] += 1
                else:
                    stats["moved"] += 1
                    line = front.measure([old.gazetteer_id], event.occurred_at)
                    moves.append(
                        {
                            "id": event.id,
                            "item": event.news_item_id,
                            "name": event.place_name_raw,
                            "type": event.event_type,
                            "hint": hint,
                            "from_gid": old.gazetteer_id,
                            "to_gid": match.gazetteer_id,
                            "from": f"{old.oblast} #{old.gazetteer_id}",
                            "to": f"{match.oblast} #{match.gazetteer_id}",
                            "km": great_circle_km(old.lat, old.lon, match.lat, match.lon),
                            "basis": match.basis,
                            "resolution": match.resolution,
                            "old_line_km": (
                                round(line[old.gazetteer_id].km, 1)
                                if old.gazetteer_id in line else None
                            ),
                            "evidence": match.evidence,
                        }
                    )
                if args.apply:
                    db.session.execute(
                        UPDATE_SQL,
                        {
                            "lon": match.lon,
                            "lat": match.lat,
                            "gid": match.gazetteer_id,
                            "eid": event.id,
                            "meta": json.dumps(geo_meta(match, hint)),
                        },
                    )
            if args.apply:
                db.session.commit()
            else:
                db.session.rollback()
            db.session.expunge_all()
            done = min(start + ITEMS_PER_CHUNK, len(item_ids))
            print(f"  {done}/{len(item_ids)} items", flush=True)

        moved_ids = [m["id"] for m in moves]
        relocated = _relocate_claims(moves, args.apply)
        linked = db.session.execute(
            text(
                "SELECT (SELECT count(DISTINCT event_id) FROM evidence_links "
                "        WHERE event_id = ANY(:ids)) AS claims, "
                "       (SELECT count(DISTINCT event_id) FROM synthesis_members "
                "        WHERE event_id = ANY(:ids)) AS reports"
            ),
            {"ids": moved_ids},
        ).first()

        if args.dump:
            Path(args.dump).write_text(json.dumps(moves, ensure_ascii=False, indent=1))
        print("\n" + ", ".join(f"{k}={v}" for k, v in sorted(stats.items())))
        if moves:
            km = sorted(m["km"] for m in moves)
            print(
                f"moves: median {km[len(km) // 2]:.0f} km, max {km[-1]:.0f} km; "
                f"by basis {dict(Counter(m['basis'] for m in moves))}; "
                f"to a neighbouring oblast {sum(m['resolution'] == 'neighbour' for m in moves)}"
            )
            print(f"moved events that are claim evidence: {linked.claims}, "
                  f"synthesis members: {linked.reports}")
            print(f"pending claims following their evidence: {len(relocated)} "
                  f"{sorted(relocated)}")
            print(f"\nlargest {args.show} moves:")
            for m in sorted(moves, key=lambda m: -m["km"])[: args.show]:
                print(
                    f"  #{m['id']:<6} {m['name'][:22]:22} {m['type'][:17]:17} "
                    f"{m['from']:>22} → {m['to']:<22} {m['km']:6.1f} km  {m['basis']}"
                )

        if args.apply and (stats["moved"] or stats["newly_placed"] or relocated):
            invalidate("api:events")
            invalidate("api:news")
            mark_frontline_dirty()
            print("\napplied; event/news caches invalidated, frontline rebuild requested")
        elif not args.apply:
            print("\ndry run — nothing written (pass --apply to write)")
    return 0


def _relocate_claims(moves: list[dict], apply: bool) -> dict[int, tuple[int, int]]:
    """Move each pending claim whose support now agrees on one new settlement.

    Returns {claim id: (old gazetteer id, new gazetteer id)}. In a dry run nothing is written and
    the planned event moves stand in for the database state.
    """
    planned = {m["id"]: m["to_gid"] for m in moves}
    support: dict[int, set] = {}
    claim_gid: dict[int, int | None] = {}
    for row in db.session.execute(CLAIM_SUPPORT_SQL, {"ids": list(planned)}):
        claim_gid[row.claim_id] = row.claim_gid
        support.setdefault(row.claim_id, set()).add(planned.get(row.event_id, row.gazetteer_id))
    relocated = {}
    for claim_id, gids in support.items():
        if len(gids) != 1:
            continue
        (gid,) = gids
        if gid is None or gid == claim_gid[claim_id]:
            continue
        relocated[claim_id] = (claim_gid[claim_id], gid)
        if apply:
            db.session.execute(RELOCATE_CLAIM_SQL, {"cid": claim_id, "gid": gid})
            audit(
                "regeocode",
                "claim.relocate",
                entity="frontline_claims",
                entity_id=str(claim_id),
                detail={"from_gazetteer_id": claim_gid[claim_id], "to_gazetteer_id": gid},
            )
    if apply:
        db.session.commit()
    return relocated


if __name__ == "__main__":
    sys.exit(main())
