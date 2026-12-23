"""ISW / Critical Threats ArcGIS adapter — Western assessed control (PLAN §8.2).

Primary source: the web map behind ISW's "Interactive Map: Russia's Invasion of Ukraine". Since
late September 2026 ISW publishes its daily update *inside that web map item* (embedded feature
collections), while the hosted feature service this adapter used to read stopped changing on
2026-09-29 and still answers normally — so "unchanged" looked healthy for two weeks. The web map
is found by title in ISW's organisation, so a re-created item is picked up too
(plans/FRONT_MOVEMENT.md §2).

Fallback: the hosted service. ISW renames services without notice, so its name is re-resolved
from the service directory whenever the configured one fails.
"""
from __future__ import annotations

import datetime as dt
import hashlib

from app import jsonutil
from celery_worker.adapters.http import FetchError, fetch

ORG_ID = "SaBe5HMtmnbqSWlu"
BASE = f"https://services5.arcgis.com/{ORG_ID}/arcgis/rest/services"
SHARING = "https://www.arcgis.com/sharing/rest"
WEBMAP_TITLE = "Assessed Control of Terrain in Ukraine"
WEBMAP_ID = "9f04944a2fe84edab9da31750c2b15eb"  # as of 2026-10-11; re-found by title if replaced
CONTROL_LAYER_TITLE = "Assessed Russian-Controlled Terrain"
ADVANCES_LAYER_TITLE = "Assessed Russian Advances"
DEFAULT_SERVICE = "VIEW_RussiaCoTinUkraine_V3"
DEFAULT_LAYER = 49
# Fallback name patterns, most specific first, used when the configured service 404s.
NAME_PATTERNS = ("RussiaCoTinUkraine", "AssessedRussianControl", "RussianControlofTerrain")

QUERY_TMPL = (
    "{base}/{service}/FeatureServer/{layer}/query"
    "?where=1%3D1&outFields={fields}&returnGeometry={geom}&f={fmt}"
)


def _query_url(service: str, layer: int, *, fields="*", geometry=True, fmt="geojson") -> str:
    return QUERY_TMPL.format(
        base=BASE,
        service=service,
        layer=layer,
        fields=fields,
        geom="true" if geometry else "false",
        fmt=fmt,
    )


def list_services() -> list[str]:
    payload = jsonutil.loads(fetch(f"{BASE}?f=json").body)
    return [s.get("name", "") for s in payload.get("services", []) if s.get("name")]


def resolve_service(preferred: str = DEFAULT_SERVICE) -> str:
    """Confirm the preferred service exists, else pick the closest name match."""
    services = list_services()
    if preferred in services:
        return preferred
    for pattern in NAME_PATTERNS:
        for name in services:
            if pattern.lower() in name.lower():
                return name
    raise FetchError("isw: no assessed-control service found in the ArcGIS directory")


def current_editdate(service: str = DEFAULT_SERVICE, layer: int = DEFAULT_LAYER) -> int | None:
    """Cheap change detection: fetch EditDate only, no geometry (PLAN §8.2)."""
    url = _query_url(service, layer, fields="EditDate", geometry=False, fmt="json")
    payload = jsonutil.loads(fetch(url).body)
    if payload.get("error"):
        raise FetchError(f"isw: {payload['error'].get('message', 'query error')}")
    dates = [
        f.get("attributes", {}).get("EditDate")
        for f in payload.get("features", [])
        if f.get("attributes", {}).get("EditDate") is not None
    ]
    return max(dates) if dates else None


def polygon_geometries(feature_collection: dict) -> list[dict]:
    out = []
    for feature in (feature_collection or {}).get("features", []) or []:
        geometry = feature.get("geometry") or {}
        if geometry.get("type") in ("Polygon", "MultiPolygon"):
            out.append(geometry)
    return out


def fetch_control(service: str | None = None, layer: int = DEFAULT_LAYER):
    """Returns (edit_date, geometries, meta). Re-resolves the service name on failure."""
    service = service or DEFAULT_SERVICE
    try:
        edit_date = current_editdate(service, layer)
    except FetchError:
        service = resolve_service()
        edit_date = current_editdate(service, layer)

    payload = jsonutil.loads(fetch(_query_url(service, layer)).body)
    if payload.get("error"):
        raise FetchError(f"isw: {payload['error'].get('message', 'query error')}")
    geometries = polygon_geometries(payload)
    if not geometries:
        raise FetchError(f"isw: {service}/{layer} returned no polygons")
    return (
        str(edit_date) if edit_date is not None else None,
        geometries,
        {"provider": "isw", "service": service, "layer": layer, "polygons": len(geometries)},
    )


# --------------------------------------------------------------------------------------------
# web map (primary)
# --------------------------------------------------------------------------------------------
def _sharing_json(path: str, **params: str) -> dict:
    from urllib.parse import urlencode

    query = urlencode({**params, "f": "json"})
    payload = jsonutil.loads(fetch(f"{SHARING}/{path}?{query}").body)
    if isinstance(payload, dict) and payload.get("error"):
        raise FetchError(f"isw: {payload['error'].get('message', 'arcgis error')}")
    return payload


def find_webmap(preferred: str | None = None) -> dict:
    """The control web map's item: {"id", "modified" (epoch ms)}.

    Searched by exact title within ISW's organisation, newest first, so a re-created item is
    found; the known id is the fallback when the search itself fails or finds nothing.
    """
    try:
        found = _sharing_json(
            "search",
            q=f'orgid:{ORG_ID} type:"Web Map" title:"{WEBMAP_TITLE}"',
            sortField="modified", sortOrder="desc", num="10",
        )
        for item in found.get("results", []):
            if item.get("title") == WEBMAP_TITLE and item.get("type") == "Web Map":
                return {"id": item["id"], "modified": int(item["modified"])}
    except FetchError:
        pass
    item = _sharing_json(f"content/items/{preferred or WEBMAP_ID}")
    return {"id": item["id"], "modified": int(item["modified"])}


def _ring_area(ring: list) -> float:
    """Shoelace signed area: positive = counter-clockwise."""
    return sum(x1 * y2 - x2 * y1 for (x1, y1, *_), (x2, y2, *_) in zip(ring, ring[1:])) / 2


def _ring_contains(ring: list, point: list) -> bool:
    x, y = point[0], point[1]
    inside = False
    for (x1, y1, *_), (x2, y2, *_) in zip(ring, ring[1:]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def esri_polygon_to_geojson(geometry: dict) -> dict | None:
    """Esri JSON rings → GeoJSON MultiPolygon.

    Esri marks outer rings clockwise and holes counter-clockwise. Each hole goes to the outer
    ring that contains it; a hole-oriented ring inside no outer ring is a mis-wound outer and
    kept as a polygon of its own rather than dropped. A hole matters here: it is ground *not*
    under Russian control inside a controlled area.
    """
    rings = [r for r in (geometry or {}).get("rings") or [] if len(r) >= 4]
    if not rings:
        return None
    outers = [r for r in rings if _ring_area(r) < 0]
    holes = [r for r in rings if _ring_area(r) >= 0]
    if not outers:  # producer ignored winding: every ring is an outer
        outers, holes = rings, []
    polygons = [[outer] for outer in outers]
    for hole in holes:
        owner = next((poly for poly in polygons if _ring_contains(poly[0], hole[0])), None)
        if owner is not None:
            owner.append(hole)
        else:
            polygons.append([hole])
    return {"type": "MultiPolygon", "coordinates": polygons}


def _layer_features(webmap: dict, title: str) -> list[dict]:
    for layer in webmap.get("operationalLayers", []):
        if layer.get("title") == title:
            features = []
            for sub in (layer.get("featureCollection") or {}).get("layers", []):
                features.extend((sub.get("featureSet") or {}).get("features", []))
            return features
    raise FetchError(f"isw: web map has no layer titled {title!r}")


def content_hash(features: list[dict]) -> str:
    """A web map re-saved with unchanged polygons is not a new version of the assessment."""
    rings = [f.get("geometry", {}).get("rings") for f in features]
    return hashlib.sha256(jsonutil.dumps(rings)).hexdigest()[:16]


def fetch_webmap(item: dict) -> dict:
    """Download the web map and extract the control and advances layers.

    Returns {"valid_at", "pub_date", "control": {"hash", "geometries"}, "advances": {...} | None,
    "meta"}. valid_at is the item's modification time — when ISW published this state; pub_date
    is ISW's own as-of date for the assessment.
    """
    webmap = jsonutil.loads(fetch(f"{SHARING}/content/items/{item['id']}/data?f=json").body)
    control = _layer_features(webmap, CONTROL_LAYER_TITLE)
    geometries = [g for g in (esri_polygon_to_geojson(f.get("geometry")) for f in control) if g]
    if not geometries:
        raise FetchError("isw: web map control layer has no polygons")
    try:
        advance_features = _layer_features(webmap, ADVANCES_LAYER_TITLE)
    except FetchError:
        advance_features = []
    advances = [g for g in (esri_polygon_to_geojson(f.get("geometry")) for f in advance_features) if g]
    pub_dates = sorted(
        {str(f.get("attributes", {}).get("pub_date")) for f in control
         if f.get("attributes", {}).get("pub_date")}
    )
    return {
        "valid_at": dt.datetime.fromtimestamp(item["modified"] / 1000, dt.timezone.utc),
        "pub_date": pub_dates[-1] if pub_dates else None,
        "control": {"hash": content_hash(control), "geometries": geometries},
        "advances": (
            {"hash": content_hash(advance_features), "geometries": advances} if advances else None
        ),
        "meta": {"provider": "isw", "source": "webmap", "webmap_id": item["id"],
                 "polygons": len(geometries)},
    }
