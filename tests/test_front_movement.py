"""Front movement arrows (plans/FRONT_MOVEMENT.md §3): per-version diffs, directions, sectors."""
from __future__ import annotations

import datetime as dt

from sqlalchemy import text

from app.extensions import db
from app.models import FrontlineChange
from app.services.front_movement import compute_missing_changes, movement_layer
from app.services.frontline import store_upstream


def _utc(days_ago: float = 0) -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_ago)


def box(x1, y1, x2, y2) -> dict:
    return {"type": "Polygon", "coordinates": [[[x1, y1], [x2, y1], [x2, y2], [x1, y2], [x1, y1]]]}


# Russian-held square, ~15 x 22 km.
HELD = box(37.0, 48.0, 37.2, 48.2)
EAST_STRIP = box(37.2, 48.05, 37.23, 48.15)       # ~2.2 x 11 km east of the square
EAST_STRIP_2 = box(37.23, 48.05, 37.26, 48.15)    # the next 2.2 km east
NORTH_NOTCH = box(37.05, 48.18, 37.15, 48.2)       # cut out of the square's north edge


def version(geoms: list[dict], days_ago: float, name: str, provider: str = "deepstate"):
    return store_upstream(provider, geoms, name, {}, valid_at=_utc(days_ago))


def held_minus(notch: dict) -> dict:
    """HELD with a notch cut out, as one GeoJSON polygon (PostGIS does the cut)."""
    from app import jsonutil

    gj = db.session.execute(
        text("SELECT ST_AsGeoJSON(ST_Difference(ST_GeomFromGeoJSON(:a), ST_GeomFromGeoJSON(:b)))"),
        {"a": jsonutil.dumps(HELD).decode(), "b": jsonutil.dumps(notch).decode()},
    ).scalar()
    return jsonutil.loads(gj)


def changes() -> list[FrontlineChange]:
    db.session.expire_all()
    return db.session.query(FrontlineChange).order_by(FrontlineChange.appeared_at,
                                                      FrontlineChange.id).all()


class TestPerVersionDiff:
    def test_a_russian_gain_points_into_the_new_ground(self):
        version([HELD], 3, "v1")
        version([HELD, EAST_STRIP], 2, "v2")
        assert compute_missing_changes()["computed"] == 2
        (change,) = changes()
        assert change.side == "ru"
        assert 20 < change.area_km2 < 28
        assert abs(change.bearing_deg - 90) < 10, "grew eastward out of the square"

    def test_a_ukrainian_gain_points_into_formerly_russian_ground(self):
        version([HELD], 3, "v1")
        version([held_minus(NORTH_NOTCH)], 2, "v2")
        compute_missing_changes()
        (change,) = changes()
        assert change.side == "ua"
        assert abs(change.bearing_deg - 180) < 10, "pushed south from the old northern line"

    def test_a_redrawn_edge_is_not_a_change(self):
        version([HELD], 3, "v1")
        version([box(37.0, 48.0, 37.201, 48.2)], 2, "v2")   # east edge moved ~75 m
        assert compute_missing_changes()["computed"] == 2
        assert changes() == []
        meta = db.session.execute(text(
            "SELECT meta->'changes'->>'patches' FROM upstream_geometries WHERE upstream_version = 'v2'"
        )).scalar()
        assert meta == "0", "a version without changes is still recorded as diffed"

    def test_each_version_is_diffed_once(self):
        version([HELD], 3, "v1")
        version([HELD, EAST_STRIP], 2, "v2")
        compute_missing_changes()
        assert compute_missing_changes()["computed"] == 0

    def test_backfilled_history_rediffs_the_next_version(self):
        version([HELD], 4, "v1")
        version([HELD, EAST_STRIP, EAST_STRIP_2], 1, "v3")
        compute_missing_changes()
        assert len(changes()) == 1 and changes()[0].area_km2 > 40

        version([HELD, EAST_STRIP], 2.5, "v2")   # stored later, depicts the middle
        assert compute_missing_changes()["computed"] == 2, "v2 is new and v3's predecessor changed"
        stored = changes()
        assert [c.side for c in stored] == ["ru", "ru"]
        assert all(20 < c.area_km2 < 28 for c in stored), "each day's strip on its own"


class TestMovementLayer:
    def arrows(self, layer=None):
        layer = layer or movement_layer()
        return [f["properties"] for f in layer["features"] if f["properties"]["kind"] == "arrow"]

    def test_adjacent_daily_gains_are_one_sector(self):
        version([HELD], 3, "v1")
        version([HELD, EAST_STRIP], 2, "v2")
        version([HELD, EAST_STRIP, EAST_STRIP_2], 1, "v3")
        compute_missing_changes()
        layer = movement_layer()
        (arrow,) = self.arrows(layer)
        assert arrow["side"] == "ru" and arrow["patches"] == 2
        assert abs(arrow["bearing"] - 90) < 10
        assert arrow["first_at"] < arrow["last_at"]
        assert arrow["recent"] is True
        kinds = sorted(f["properties"]["kind"] for f in layer["features"])
        assert kinds == ["arrow", "outline"]
        assert layer["meta"]["sectors"] == 1

    def test_the_window_ends_at_the_instant_shown(self):
        version([HELD], 20, "v1")
        version([HELD, EAST_STRIP], 18, "v2")              # outside a 14-day window
        version([HELD, EAST_STRIP, EAST_STRIP_2], 10, "v3")  # inside, but older than a week
        compute_missing_changes()
        (arrow,) = self.arrows()
        assert arrow["recent"] is False and arrow["patches"] == 1
        # Time travel to 17 days ago: only the first change exists yet.
        (then,) = self.arrows(movement_layer(_utc(17)))
        assert then["last_at"] < _utc(17).isoformat()

    def test_isw_opinion(self):
        version([HELD], 3, "v1")
        version([HELD, EAST_STRIP], 2, "v2")
        compute_missing_changes()
        assert self.arrows()[0]["isw"] == "none"

        version([HELD], 2.5, "isw-old", provider="isw")
        assert self.arrows()[0]["isw"] == "older", "ISW's map predates the change"

        version([HELD], 1, "isw-new", provider="isw")
        assert self.arrows()[0]["isw"] == "differs", "ISW still shows the strip as not Russian"

        version([EAST_STRIP], 1, "isw-adv", provider="isw_advances")
        arrow = self.arrows()[0]
        assert arrow["isw"] == "agrees", "ISW's 'advanced into' counts as agreement"
        assert arrow["isw_share"] > 0.95

    def test_isw_partly_agrees(self):
        version([HELD], 3, "v1")
        version([HELD, EAST_STRIP], 2, "v2")
        compute_missing_changes()
        version([HELD], 1, "isw", provider="isw")
        # ISW books only the strip's western 40% as advanced into.
        version([box(37.2, 48.05, 37.212, 48.15)], 1, "isw-adv", provider="isw_advances")
        arrow = self.arrows()[0]
        assert arrow["isw"] == "partly"
        assert 0.3 < arrow["isw_share"] < 0.5

    def test_a_ukrainian_arrow_agrees_when_isw_no_longer_shows_russians(self):
        version([HELD], 3, "v1")
        version([held_minus(NORTH_NOTCH)], 2, "v2")
        compute_missing_changes()
        version([held_minus(NORTH_NOTCH)], 1, "isw", provider="isw")
        arrow = self.arrows()[0]
        assert arrow["side"] == "ua" and arrow["isw"] == "agrees"

    def test_small_sectors_draw_nothing(self, monkeypatch):
        import dataclasses

        from app.config import settings

        version([HELD], 3, "v1")
        version([HELD, EAST_STRIP], 2, "v2")
        compute_missing_changes()
        monkeypatch.setattr("app.services.front_movement.settings",
                            dataclasses.replace(settings, front_move_min_km2=100.0))
        assert movement_layer()["features"] == []

    def test_the_frontline_api_serves_the_layer(self, client):
        version([HELD], 3, "v1")
        version([HELD, EAST_STRIP], 2, "v2")
        compute_missing_changes()
        data = client.get("/api/frontline").get_json()
        assert data["movement"]["meta"]["days"] == 14
        assert any(f["properties"]["kind"] == "arrow" for f in data["movement"]["features"])

    def test_a_movement_failure_never_costs_the_frontline(self, client, monkeypatch):
        def explode(*_a, **_k):
            raise RuntimeError("boom")

        monkeypatch.setattr("app.services.front_movement.movement_layer", explode)
        data = client.get("/api/frontline").get_json()
        assert data["movement"]["features"] == []
        assert "layers" in data
