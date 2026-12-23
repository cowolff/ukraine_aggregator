"""ISW from the web map behind its interactive map (plans/FRONT_MOVEMENT.md §2), the hosted
service as fallback, and the builder's staleness flag."""
from __future__ import annotations

import datetime as dt

import pytest

from app import jsonutil
from app.extensions import db
from app.models import UpstreamGeometry
from app.services.frontline import build, store_upstream
from celery_worker.adapters import isw_arcgis
from celery_worker.adapters.http import FetchError, Fetched

# ~105,000 km²: inside the plausibility band a control layer must meet.
CONTROL_RING = [[33.0, 46.0], [33.0, 48.5], [38.0, 48.5], [38.0, 46.0], [33.0, 46.0]]  # clockwise
HOLE_RING = [[34.0, 47.0], [35.0, 47.0], [35.0, 47.5], [34.0, 47.5], [34.0, 47.0]]     # counter-clockwise
ADVANCE_RING = [[38.0, 47.0], [38.0, 47.2], [38.2, 47.2], [38.2, 47.0], [38.0, 47.0]]


def webmap(control_rings=None, pub_date="2026-10-10") -> dict:
    def layer(title, rings):
        return {"title": title, "featureCollection": {"layers": [{"featureSet": {"features": [
            {"attributes": {"OBJECTID": 1, "pub_date": pub_date},
             "geometry": {"rings": rings, "spatialReference": {"wkid": 4326}}}]}}]}}

    return {"operationalLayers": [
        {"title": "Ukrainian Settlements", "url": "https://example.test/FeatureServer/0"},
        layer(isw_arcgis.CONTROL_LAYER_TITLE, control_rings or [CONTROL_RING]),
        layer(isw_arcgis.ADVANCES_LAYER_TITLE, [ADVANCE_RING]),
    ]}


class TestEsriRings:
    def test_a_hole_stays_a_hole(self):
        geo = isw_arcgis.esri_polygon_to_geojson({"rings": [CONTROL_RING, HOLE_RING]})
        assert geo["type"] == "MultiPolygon"
        assert len(geo["coordinates"]) == 1 and len(geo["coordinates"][0]) == 2

    def test_two_outer_rings_are_two_polygons(self):
        other = [[39.0, 46.0], [39.0, 46.5], [39.5, 46.5], [39.5, 46.0], [39.0, 46.0]]
        geo = isw_arcgis.esri_polygon_to_geojson({"rings": [CONTROL_RING, other]})
        assert len(geo["coordinates"]) == 2

    def test_rings_wound_the_wrong_way_are_kept_as_outers(self):
        geo = isw_arcgis.esri_polygon_to_geojson({"rings": [list(reversed(CONTROL_RING))]})
        assert len(geo["coordinates"]) == 1

    def test_no_rings_is_none(self):
        assert isw_arcgis.esri_polygon_to_geojson({"rings": []}) is None


class TestWebmapAdapter:
    def test_extracts_control_and_advances(self, monkeypatch):
        body = jsonutil.dumps(webmap())
        monkeypatch.setattr(isw_arcgis, "fetch", lambda url, **kw: Fetched(200, body))
        data = isw_arcgis.fetch_webmap({"id": "abc", "modified": 1791661500000})
        assert data["pub_date"] == "2026-10-10"
        assert data["valid_at"] == dt.datetime.fromtimestamp(1791661500, dt.timezone.utc)
        assert len(data["control"]["geometries"]) == 1
        assert data["advances"] and data["advances"]["hash"] != data["control"]["hash"]

    def test_a_missing_control_layer_is_an_error(self, monkeypatch):
        body = jsonutil.dumps({"operationalLayers": []})
        monkeypatch.setattr(isw_arcgis, "fetch", lambda url, **kw: Fetched(200, body))
        with pytest.raises(FetchError, match="no layer titled"):
            isw_arcgis.fetch_webmap({"id": "abc", "modified": 1})

    def test_finds_the_web_map_by_title(self, monkeypatch):
        results = {"results": [
            {"id": "story", "type": "StoryMap", "title": isw_arcgis.WEBMAP_TITLE, "modified": 9},
            {"id": "new-map", "type": "Web Map", "title": isw_arcgis.WEBMAP_TITLE, "modified": 7},
        ]}
        monkeypatch.setattr(isw_arcgis, "fetch", lambda url, **kw: Fetched(200, jsonutil.dumps(results)))
        assert isw_arcgis.find_webmap() == {"id": "new-map", "modified": 7}

    def test_falls_back_to_the_known_item_when_search_fails(self, monkeypatch):
        def fake(url, **kw):
            if "/search?" in url:
                raise FetchError("search down")
            assert isw_arcgis.WEBMAP_ID in url
            return Fetched(200, jsonutil.dumps({"id": isw_arcgis.WEBMAP_ID, "modified": 5}))

        monkeypatch.setattr(isw_arcgis, "fetch", fake)
        assert isw_arcgis.find_webmap()["id"] == isw_arcgis.WEBMAP_ID


class TestPullIsw:
    @pytest.fixture
    def source(self, make_source):
        return make_source("western", type_="api", meta={"adapter": "isw"})

    def _stub(self, monkeypatch, modified=1791661500000, rings=None):
        """The web map item at `modified`; counts downloads of its 4 MB data."""
        calls = {"downloads": 0}
        body = jsonutil.dumps(webmap(rings))
        monkeypatch.setattr(isw_arcgis, "find_webmap",
                            lambda preferred=None: {"id": "wm", "modified": modified})

        def fetch(url, **kw):
            calls["downloads"] += 1
            return Fetched(200, body)

        monkeypatch.setattr(isw_arcgis, "fetch", fetch)
        return calls

    def _rows(self, provider="isw"):
        db.session.expire_all()
        return db.session.query(UpstreamGeometry).filter_by(provider=provider).all()

    def test_stores_control_and_advances(self, source, monkeypatch):
        from celery_worker.tasks.frontline import pull_isw

        self._stub(monkeypatch)
        result = pull_isw()
        assert result["status"] == "stored" and result["source"] == "webmap"
        (control,) = self._rows("isw")
        assert control.meta["source"] == "webmap" and control.meta["pub_date"] == "2026-10-10"
        assert control.valid_at == dt.datetime.fromtimestamp(1791661500, dt.timezone.utc)
        assert len(self._rows("isw_advances")) == 1

    def test_an_unchanged_modified_time_skips_the_download(self, source, monkeypatch):
        from celery_worker.tasks.frontline import pull_isw

        calls = self._stub(monkeypatch)
        pull_isw()
        assert pull_isw()["status"] == "unchanged"
        assert calls["downloads"] == 1

    def test_a_resave_with_identical_polygons_stores_nothing(self, source, monkeypatch):
        from celery_worker.tasks.frontline import pull_isw

        self._stub(monkeypatch)
        pull_isw()
        self._stub(monkeypatch, modified=1791661600000)
        assert pull_isw()["status"] == "unchanged"
        assert len(self._rows("isw")) == 1

    def test_the_fallback_never_rolls_isw_back(self, source, monkeypatch):
        """With the web map briefly unreachable, the frozen hosted service must not replace a
        newer assessment."""
        from celery_worker.tasks.frontline import pull_isw

        self._stub(monkeypatch)
        pull_isw()

        def no_webmap(preferred=None):
            raise FetchError("arcgis down")

        monkeypatch.setattr(isw_arcgis, "find_webmap", no_webmap)
        frozen_ms = str(int(dt.datetime(2026, 9, 29, tzinfo=dt.timezone.utc).timestamp() * 1000))
        monkeypatch.setattr(isw_arcgis, "fetch_control", lambda service=None: (
            frozen_ms, [{"type": "Polygon", "coordinates": [CONTROL_RING]}],
            {"provider": "isw", "service": "VIEW_RussiaCoTinUkraine_V3", "layer": 49, "polygons": 1},
        ))
        assert pull_isw()["status"] == "unchanged"
        assert len(self._rows("isw")) == 1


class TestStaleness:
    SQUARE = {"type": "Polygon", "coordinates": [CONTROL_RING]}

    def test_an_old_isw_map_is_flagged(self):
        now = dt.datetime.now(dt.timezone.utc)
        store_upstream("deepstate", [self.SQUARE], "ds", {}, valid_at=now - dt.timedelta(hours=6))
        store_upstream("isw", [self.SQUARE], "isw", {}, valid_at=now - dt.timedelta(days=12))
        meta = build(force=True)["meta"]
        assert meta["degraded"] == "stale_upstream:isw"
        assert meta["isw_valid_at"] and meta["deepstate_valid_at"]

    def test_fresh_maps_are_not_flagged(self):
        now = dt.datetime.now(dt.timezone.utc)
        store_upstream("deepstate", [self.SQUARE], "ds", {}, valid_at=now - dt.timedelta(hours=6))
        store_upstream("isw", [self.SQUARE], "isw", {}, valid_at=now - dt.timedelta(hours=20))
        assert build(force=True)["meta"]["degraded"] is None
