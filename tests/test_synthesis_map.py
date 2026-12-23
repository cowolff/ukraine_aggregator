"""One map marker per published synthesized report (plans/INSIGHT_CONTEXT.md §5): placement at the
most precise member point, member tagging in /api/events, and the step-aside rules."""
from __future__ import annotations

import dataclasses
import datetime as dt
import importlib.util
from pathlib import Path

from sqlalchemy import text

from app.config import settings
from app.extensions import db
from app.models import SynthesizedReport
from app.services import llm
from app.services.synthesis import cluster_events

ROOT = Path(__file__).resolve().parents[1]


def _utc(hours_ago: float = 0) -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours_ago)


def _gazetteer(name: str, population: int | None, lat: float, lon: float) -> int:
    row = db.session.execute(
        text(
            "INSERT INTO gazetteer (name_uk, name_en, name_search, population, geom) "
            "VALUES (:n, :n, lower(:n), :pop, ST_SetSRID(ST_MakePoint(:lon, :lat), 4326)) "
            "RETURNING id"
        ),
        {"n": name, "pop": population, "lat": lat, "lon": lon},
    ).first()
    db.session.commit()
    return row.id


def _geocoded(event, gazetteer_id: int, resolution: str = "hinted") -> None:
    """Turn a fixture event (explicit coordinates by default) into a gazetteer match."""
    db.session.execute(
        text(
            "UPDATE extracted_events SET coord_source = 'gazetteer_match', gazetteer_id = :g, "
            "geo_meta = CAST(:meta AS jsonb) WHERE id = :eid"
        ),
        {"g": gazetteer_id, "meta": f'{{"resolution": "{resolution}"}}', "eid": event.id},
    )
    db.session.commit()


def _report() -> SynthesizedReport:
    db.session.expire_all()
    (report,) = db.session.query(SynthesizedReport).all()
    return report


def _point(report: SynthesizedReport) -> tuple[float, float]:
    row = db.session.execute(
        text("SELECT ST_X(display_geom) AS lon, ST_Y(display_geom) AS lat "
             "FROM synthesized_reports WHERE id = :id"),
        {"id": report.id},
    ).first()
    return round(row.lon, 4), round(row.lat, 4)


def _publish(report_id: int | None = None) -> SynthesizedReport:
    """Mark the (only) report as synthesized, as the LLM stage would."""
    report = db.session.get(SynthesizedReport, report_id) if report_id else _report()
    report.headline_en = "Merged headline"
    report.summary_en = "Merged summary."
    report.llm_status = "done"
    report.synthesized_member_count = report.member_count
    db.session.commit()
    return report


def _three_sources(make_source, make_event, *, event_type="shelling", lat=48.0, lon=37.0,
                   hours_ago=(0, 0, 0)):
    return [
        make_event(make_source(perspective), event_type=event_type, lat=lat, lon=lon,
                   occurred_at=_utc(h))
        for perspective, h in zip(("ukrainian", "russian", "western"), hours_ago)
    ]


def _synth_features(payload):
    return [f for f in payload["features"] if f["properties"].get("kind") == "synthesis"]


def _tagged(payload):
    return [f for f in payload["features"] if "synth_id" in f["properties"]
            and f["properties"].get("kind") != "synthesis"]


class TestDisplayPoint:
    def test_explicit_coordinates_beat_gazetteer_matches(self, make_source, make_event):
        city = _gazetteer("Testgrad", 900_000, 48.0, 37.0)
        events = _three_sources(make_source, make_event)
        for event in events[:2]:
            _geocoded(event, city)
        db.session.execute(  # the explicit one, ~1.1 km north of the city centre
            text("UPDATE extracted_events SET geom = ST_SetSRID(ST_MakePoint(37.0, 48.01), 4326) "
                 "WHERE id = :id"), {"id": events[2].id})
        db.session.commit()
        cluster_events()
        report = _report()
        assert _point(report) == (37.0, 48.01)
        assert report.display_meta["precision"] == "explicit"
        assert report.display_meta["event_id"] == events[2].id

    def test_a_smaller_place_beats_the_city_centre(self, make_source, make_event):
        city = _gazetteer("Testgrad", 2_900_000, 48.0, 37.0)
        district = _gazetteer("Testgrad District", 290_000, 48.012, 37.01)
        events = _three_sources(make_source, make_event)
        _geocoded(events[0], city)
        _geocoded(events[1], city)
        _geocoded(events[2], district)
        db.session.execute(
            text("UPDATE extracted_events SET geom = ST_SetSRID(ST_MakePoint(37.01, 48.012), 4326) "
                 "WHERE id = :id"), {"id": events[2].id})
        db.session.commit()
        cluster_events()
        report = _report()
        assert _point(report) == (37.01, 48.012)
        assert report.display_meta == {"event_id": events[2].id, "precision": "gazetteer",
                                       "place": "Testgrad District",
                                       "source": report.display_meta["source"]}

    def test_a_confident_match_beats_a_fallback_one(self, make_source, make_event):
        city = _gazetteer("Testgrad", 900_000, 48.0, 37.0)
        village = _gazetteer("Testvillage", 300, 48.01, 37.0)
        events = _three_sources(make_source, make_event)
        _geocoded(events[0], city)
        _geocoded(events[1], village, resolution="fallback")
        _geocoded(events[2], city)
        db.session.execute(
            text("UPDATE extracted_events SET geom = ST_SetSRID(ST_MakePoint(37.0, 48.01), 4326) "
                 "WHERE id = :id"), {"id": events[1].id})
        db.session.commit()
        cluster_events()
        assert _point(_report()) == (37.0, 48.0)

    def test_the_more_reliable_source_breaks_a_tie(self, make_source, make_event):
        make_event(make_source("russian", tier=3), event_type="shelling", lat=48.0, lon=37.0)
        make_event(make_source("ukrainian", tier=1), event_type="shelling", lat=48.01, lon=37.0)
        make_event(make_source("western", tier=2), event_type="shelling", lat=48.005, lon=37.0)
        cluster_events()
        assert _point(_report()) == (37.0, 48.01)

    def test_migration_backfill_matches_the_recompute(self, make_source, make_event):
        city = _gazetteer("Testgrad", 2_900_000, 48.0, 37.0)
        events = _three_sources(make_source, make_event)
        _geocoded(events[0], city)
        cluster_events()
        expected_point, expected_meta = _point(_report()), _report().display_meta

        db.session.execute(text(
            "UPDATE synthesized_reports SET display_geom = NULL, display_meta = '{}'"))
        spec = importlib.util.spec_from_file_location(
            "m0012", ROOT / "migrations" / "versions" / "0012_synthesis_display.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        db.session.execute(text(module.BACKFILL))
        db.session.commit()
        assert _point(_report()) == expected_point
        assert _report().display_meta == expected_meta


class TestEventsCollapse:
    def test_a_published_report_collapses_its_members(self, client, make_source, make_event):
        _three_sources(make_source, make_event)
        cluster_events()
        report = _publish()
        payload = client.get("/api/events").get_json()

        (marker,) = _synth_features(payload)
        props = marker["properties"]
        assert props["synth_id"] == report.id
        assert props["headline"] == "Merged headline"
        assert props["verdict"] == report.credibility
        assert props["credibility"]["verdict"] == report.credibility
        assert props["member_count"] == 3 and props["sources"] == 3
        assert 0 <= props["lean"] <= 1
        assert marker["geometry"]["coordinates"] == [37.0, 48.0]
        assert len(_tagged(payload)) == 3, "members stay in the payload, tagged"
        assert payload["meta"]["collapsed"] == 3 and payload["meta"]["synthesized"] == 1

    def test_unpublished_and_hidden_reports_collapse_nothing(self, client, make_source,
                                                             make_event):
        _three_sources(make_source, make_event)
        cluster_events()  # armed, never synthesized
        payload = client.get("/api/events").get_json()
        assert _synth_features(payload) == [] and _tagged(payload) == []

        report = _publish()
        report.visible = False
        db.session.commit()
        from app.services.cache import invalidate

        invalidate("api:events")
        payload = client.get("/api/events").get_json()
        assert _synth_features(payload) == [] and _tagged(payload) == []
        assert len(payload["features"]) == 3

    def test_a_report_being_resynthesized_stays_published(self, client, make_source,
                                                          make_event):
        """Its previous text stays up; the map must not flicker back to the stack meanwhile."""
        _three_sources(make_source, make_event)
        cluster_events()
        report = _publish()
        report.llm_status = "pending"
        db.session.commit()
        assert len(_synth_features(client.get("/api/events").get_json())) == 1
        assert len(client.get("/api/synthesis").get_json()["items"]) == 1

    def test_blackout_over_the_display_point_hands_members_back(self, client, make_source,
                                                                make_event):
        events = _three_sources(make_source, make_event)
        db.session.execute(  # the precise (display) member sits ~2.2 km north of the others
            text("UPDATE extracted_events SET geom = ST_SetSRID(ST_MakePoint(37.0, 48.02), 4326) "
                 "WHERE id = :id"), {"id": events[0].id})
        db.session.execute(text(
            "UPDATE sources SET reliability_tier = 1 WHERE id = (SELECT n.source_id FROM "
            "news_items n JOIN extracted_events e ON e.news_item_id = n.id WHERE e.id = :id)"),
            {"id": events[0].id})
        db.session.commit()
        cluster_events()
        _publish()
        db.session.execute(text(
            "INSERT INTO blackout_zones (name, geom, active) VALUES ('z', ST_GeomFromText("
            "'POLYGON((36.99 48.015, 37.01 48.015, 37.01 48.025, 36.99 48.025, 36.99 48.015))',"
            " 4326), true)"))
        db.session.commit()
        payload = client.get("/api/events").get_json()
        assert _synth_features(payload) == [], "the report is withheld"
        assert len(payload["features"]) == 2, "the masked member stays masked, the rest return"
        assert _tagged(payload) == []

    def test_a_perspective_filter_turns_collapsing_off(self, client, make_source, make_event):
        _three_sources(make_source, make_event)
        cluster_events()
        _publish()
        payload = client.get("/api/events?perspectives=ukrainian,russian,western").get_json()
        assert _synth_features(payload) == [] and _tagged(payload) == []
        assert len(payload["features"]) == 3

    def test_a_type_filter_excluding_the_report_type_turns_collapsing_off(
            self, client, make_source, make_event):
        make_event(make_source("ukrainian"), event_type="shelling", lat=48.0, lon=37.0)
        make_event(make_source("russian"), event_type="shelling", lat=48.0, lon=37.0)
        make_event(make_source("western"), event_type="deep_strike", lat=48.0, lon=37.0)
        cluster_events()
        assert _publish().event_type == "shelling"
        payload = client.get("/api/events?types=deep_strike").get_json()
        assert _synth_features(payload) == [] and _tagged(payload) == []
        assert len(payload["features"]) == 1, "the deep strike member shows on its own"

    def test_time_travel_before_the_report_existed_shows_members(self, client, make_source,
                                                                 make_event):
        _three_sources(make_source, make_event, hours_ago=(10, 8, 6))
        cluster_events()
        _publish()
        window = f"from={_utc(20).isoformat()}&to={_utc(7).isoformat()}"
        payload = client.get(f"/api/events?{window}".replace("+", "%2B")).get_json()
        assert _synth_features(payload) == [] and _tagged(payload) == []
        assert len(payload["features"]) == 2

    def test_the_cluster_threshold_counts_collapsed_markers(self, client, make_source,
                                                            make_event, monkeypatch):
        monkeypatch.setattr("app.api.events.settings",
                            dataclasses.replace(settings, events_cluster_threshold=2))
        _three_sources(make_source, make_event)
        cluster_events()
        _publish()
        assert client.get("/api/events").get_json()["meta"]["clustered"] is False, \
            "one report marker is under the threshold"
        filtered = client.get("/api/events?perspectives=ukrainian,russian,western").get_json()
        assert filtered["meta"]["clustered"] is True, "three uncollapsed markers are over it"

    def test_publishing_invalidates_the_events_cache(self, client, make_source, make_event,
                                                     monkeypatch):
        from celery_worker.tasks.synthesize import synthesize_reports_batch

        _three_sources(make_source, make_event)
        cluster_events()
        assert _synth_features(client.get("/api/events").get_json()) == []
        monkeypatch.setattr(llm, "synthesize_batch", lambda items: {
            i["idx"]: {"idx": i["idx"], "headline": "H", "summary": "S"} for i in items
        })
        synthesize_reports_batch()
        assert len(_synth_features(client.get("/api/events").get_json())) == 1


class TestSynthesisAPIPoint:
    def test_serves_the_display_point_and_placement(self, client, make_source, make_event):
        make_event(make_source("russian", tier=3), event_type="shelling", lat=48.0, lon=37.0)
        make_event(make_source("ukrainian", tier=1), event_type="shelling", lat=48.01, lon=37.0)
        make_event(make_source("western", tier=2), event_type="shelling", lat=48.0, lon=37.0)
        cluster_events()
        _publish()
        (item,) = client.get("/api/synthesis").get_json()["items"]
        assert [round(c, 4) for c in item["point"]] == [37.0, 48.01]
        assert item["placement"]["precision"] == "explicit"
        assert item["centroid"] != item["point"], "the centroid stays the members' mean"
