"""Context-aware placement: the front line and co-mentioned places settle same-named settlements.

The scenario line is a box of Russian-held territory, lon 37–38 × lat 47–48. At lat 47.5 one
degree of longitude is ~75 km, so a point 0.05° outside the western edge is ~4 km from the line
and the box centre is ~38 km deep in the occupied rear.
"""
from __future__ import annotations

import datetime as dt
import json

import pytest
from sqlalchemy import text

from app.extensions import db
from app.services.geocode import (
    FrontLine,
    PlaceContext,
    co_mentions,
    match_place,
    name_search_value,
)

BOX = "MULTIPOLYGON(((37.0 47.0, 38.0 47.0, 38.0 48.0, 37.0 48.0, 37.0 47.0)))"

# name_uk, oblast, lon, lat, population — insertion order fixes the ids, so the first row of a
# name is what the plain population/id tie-break picks.
PLACES = [
    # The 9106 shape: both hinted readings deep in the rear, the real one an oblast over.
    ("Тестове", "zaporizhzhia", 37.50, 47.50, None),
    ("Тестове", "zaporizhzhia", 37.45, 47.45, None),
    ("Тестове", "dnipropetrovsk", 36.95, 47.50, None),
    ("Тестове", "kirovohrad", 36.99, 47.50, None),      # nearer still, but not a neighbour
    # Same oblast: the far one sorts first.
    ("Пробне", "donetsk", 36.00, 47.50, None),
    ("Пробне", "donetsk", 37.05, 47.50, None),
    ("Якірне", "donetsk", 37.07, 47.52, None),          # unique — anchors the near Пробне
    # Cross-oblast namesakes, no hint.
    ("Спірне", "donetsk", 37.05, 47.60, None),
    ("Спірне", "sumy", 34.50, 51.00, None),
    # A real town far from the line against a frontline hamlet.
    ("Містове", "donetsk", 36.00, 47.80, 50000),
    ("Містове", "donetsk", 37.05, 47.80, None),
    # A compound name containing the query sits nearer the line.
    ("Вузлове", "donetsk", 36.20, 47.50, None),
    ("Вузлове-Північне", "donetsk", 37.05, 47.40, None),
    # Both hundreds of km from the line: distance to it is no evidence.
    ("Далеке", "kyiv", 30.50, 50.45, None),
    ("Далеке", "kyiv", 30.60, 50.40, None),
]


@pytest.fixture
def places(db_session):
    ids: dict[tuple[str, str], list[int]] = {}
    for name, oblast, lon, lat, pop in PLACES:
        row = db_session.execute(
            text(
                "INSERT INTO gazetteer (name_uk, name_search, oblast, population, geom) "
                "VALUES (:uk, :search, :oblast, :pop, ST_SetSRID(ST_MakePoint(:lon, :lat), 4326)) "
                "RETURNING id"
            ),
            {
                "uk": name, "search": name_search_value(name), "oblast": oblast,
                "pop": pop, "lon": lon, "lat": lat,
            },
        ).first()
        ids.setdefault((name, oblast), []).append(row.id)
    db_session.commit()
    return ids


@pytest.fixture
def front_context(make_snapshot):
    make_snapshot(BOX)

    def _context(**kw):
        return PlaceContext(front=FrontLine(), at=dt.datetime.now(dt.timezone.utc), **kw)

    return _context


class TestCoMentions:
    def test_case_endings_and_sentences(self):
        body = (
            "На Олександрівському напрямку ворог атакував у бік Тернового та Січневого. "
            "На Гуляйпільському напрямку бої в районі Різдвянки."
        )
        found = co_mentions(body, ["Тернове", "Січневе", "Різдвянка"])
        assert found["Тернове"] == {"Січневе"}
        assert found["Січневе"] == {"Тернове"}
        assert found["Різдвянка"] == set(), "a different sentence is a different axis"

    def test_abbreviation_does_not_end_the_sentence(self):
        found = co_mentions("Обстріл н.п. Тернове та с. Січневе.", ["Тернове", "Січневе"])
        assert found["Тернове"] == {"Січневе"}

    def test_inflection_slack_is_bounded(self):
        # "Мирне" must not be found inside "Мирноград".
        found = co_mentions("Бої біля Мирнограда та Тернового.", ["Мирне", "Тернове"])
        assert found["Тернове"] == set()

    def test_multiword_names_and_cross_script(self):
        found = co_mentions(
            "Атаки біля Нового Запоріжжя і Терновое.", ["Нове Запоріжжя", "Тернове"]
        )
        assert found["Нове Запоріжжя"] == {"Тернове"}

    def test_spelling_variants_of_one_place_are_not_siblings(self):
        found = co_mentions("Удар по Терновому.", ["Тернове", "тернове"])
        assert found["Тернове"] == set()


class TestFrontPreference:
    def test_without_context_the_old_tie_break_stands(self, places):
        match = match_place("Пробне", "donetsk")
        assert match.gazetteer_id == places[("Пробне", "donetsk")][0]
        assert match.basis == "tie"

    def test_front_event_prefers_the_reading_near_the_line(self, places, front_context):
        match = match_place("Пробне", "donetsk", front_context())
        assert match.gazetteer_id == places[("Пробне", "donetsk")][1]
        assert match.basis == "front"
        assert match.evidence["line_km"] < 10

    def test_deep_rear_readings_pull_in_the_neighbouring_oblast(self, places, front_context):
        """The event #9106 bug: the hint names the wrong oblast and both of its readings are
        deep in the occupied rear; the one under attack is near the line, one oblast over."""
        assert match_place("Тестове", "zaporizhzhia").oblast == "zaporizhzhia"
        match = match_place("Тестове", "zaporizhzhia", front_context())
        assert match.gazetteer_id == places[("Тестове", "dnipropetrovsk")][0]
        assert match.resolution == "neighbour"
        assert not match.ambiguous

    def test_neighbour_search_stays_in_bordering_oblasts(self, places, front_context):
        # Kirovohrad's reading is nearest the line of all but does not border Zaporizhzhia.
        match = match_place("Тестове", "zaporizhzhia", front_context())
        assert match.oblast != "kirovohrad"

    def test_neighbour_search_needs_a_front_event(self, places):
        # Same hint, no front context (a deep strike): the hinted oblast is kept.
        match = match_place("Тестове", "zaporizhzhia", PlaceContext())
        assert match.oblast == "zaporizhzhia" and match.resolution == "hinted"

    def test_decisive_evidence_resolves_cross_oblast_ambiguity(self, places, front_context):
        assert match_place("Спірне").ambiguous is True
        match = match_place("Спірне", None, front_context())
        assert match.ambiguous is False and match.oblast == "donetsk"

    def test_a_real_town_still_beats_a_frontline_hamlet(self, places, front_context):
        match = match_place("Містове", "donetsk", front_context())
        assert match.gazetteer_id == places[("Містове", "donetsk")][0]
        assert match.basis == "population"

    def test_compound_names_do_not_capture_the_plain_name(self, places, front_context):
        match = match_place("Вузлове", "donetsk", front_context())
        assert match.name == "Вузлове"

    def test_far_from_the_line_is_equally_far(self, places, front_context):
        match = match_place("Далеке", "kyiv", front_context())
        assert match.basis == "tie"
        assert match.gazetteer_id == places[("Далеке", "kyiv")][0]

    def test_no_snapshot_means_no_front_evidence(self, places):
        context = PlaceContext(front=FrontLine(), at=dt.datetime.now(dt.timezone.utc))
        match = match_place("Пробне", "donetsk", context)
        assert match.basis == "tie"


class TestSiblingAnchors:
    def test_anchor_picks_the_reading_beside_it(self, places):
        context = PlaceContext(anchors=((47.52, 37.07),))
        match = match_place("Пробне", "donetsk", context)
        assert match.gazetteer_id == places[("Пробне", "donetsk")][1]
        assert match.basis == "siblings"

    def test_distant_anchors_say_nothing(self, places):
        context = PlaceContext(anchors=((50.45, 30.52),))   # Kyiv, far from both
        match = match_place("Пробне", "donetsk", context)
        assert match.basis == "tie"


class TestPlacementTask:
    def _event(self, make_source, make_event, *, name, body, event_type="deep_strike", hint=None):
        event = make_event(make_source("ukrainian"), event_type=event_type, lat=None, lon=None)
        db.session.execute(
            text(
                "UPDATE extracted_events SET place_name_raw = :name, "
                "llm_raw = CAST(:raw AS jsonb) WHERE id = :id"
            ),
            {"id": event.id, "name": name, "raw": json.dumps({"oblast": hint})},
        )
        db.session.execute(
            text("UPDATE news_items SET body = :body WHERE id = :id"),
            {"id": event.news_item_id, "body": body},
        )
        db.session.commit()
        return event

    def _sibling(self, event, name):
        from app.models import ExtractedEvent

        sibling = ExtractedEvent(
            news_item_id=event.news_item_id,
            event_type=event.event_type,
            place_name_raw=name,
            occurred_at=event.occurred_at,
            llm_raw={"oblast": "donetsk"},
        )
        db.session.add(sibling)
        db.session.commit()
        return sibling

    def _placed(self, event_id):
        return db.session.execute(
            text("SELECT gazetteer_id, geo_meta FROM extracted_events WHERE id = :id"),
            {"id": event_id},
        ).first()

    def test_same_sentence_sibling_places_the_event(self, places, make_source, make_event):
        from celery_worker.tasks.geocode import geocode_pending

        event = self._event(
            make_source, make_event, name="Пробне", hint="donetsk",
            body="Удари по Пробному та Якірному вночі.",
        )
        self._sibling(event, "Якірне")
        geocode_pending()
        row = self._placed(event.id)
        assert row.gazetteer_id == places[("Пробне", "donetsk")][1]
        assert row.geo_meta["basis"] == "siblings"
        assert row.geo_meta["anchor_km"] < 5

    def test_other_sentence_sibling_does_not(self, places, make_source, make_event):
        from celery_worker.tasks.geocode import geocode_pending

        event = self._event(
            make_source, make_event, name="Пробне", hint="donetsk",
            body="Удар по Пробному. Окремо повідомили про вибухи в Якірному.",
        )
        self._sibling(event, "Якірне")
        geocode_pending()
        row = self._placed(event.id)
        assert row.gazetteer_id == places[("Пробне", "donetsk")][0]
        assert row.geo_meta["basis"] == "tie"

    def test_front_event_is_placed_one_oblast_over(
        self, places, make_source, make_event, make_snapshot
    ):
        from celery_worker.tasks.geocode import geocode_pending

        make_snapshot(BOX)
        event = self._event(
            make_source, make_event, name="Тестове", hint="zaporizhzhia", event_type="shelling",
            body="На Олександрівському напрямку ворог один раз атакував у бік Тестового.",
        )
        geocode_pending()
        row = self._placed(event.id)
        assert row.gazetteer_id == places[("Тестове", "dnipropetrovsk")][0]
        assert row.geo_meta["resolution"] == "neighbour"
        assert row.geo_meta["hint"] == "zaporizhzhia"
