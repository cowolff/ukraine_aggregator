# Front movement arrows, and the ISW feed repair

Status: **implemented** (2026-10-11). Numbers marked *(tune)* are starting points.

## 1. Goal

Show where the line of contact moved over the last two weeks: one small arrow per sector,
pointing the way the line moved, red for Russian advances and blue for Ukrainian ones. Older
changes fade, and hovering an arrow gives the area, the dates and whether ISW's map agrees.

Building this exposed a broken input: ISW's map in our data had not changed since 2026-09-29.
That was repaired first (§2), because it also degraded the red layer itself.

## 2. ISW feed repair

### 2.1 What happened

`celery_worker/adapters/isw_arcgis.py` read the hosted feature service
`VIEW_RussiaCoTinUkraine_V3`, layer 49, and polled its `EditDate`. ISW last edited that layer
on 2026-09-29. Its related layers (`AssessedRussianAdvanceInUkraine_V2_view`,
`View_AssessedRussianInfiltrationAreasinUkraine_V4`) stopped on the same days.

ISW kept publishing daily, but *inside the web map item* behind its StoryMap "Interactive Map:
Russia's Invasion of Ukraine". The web map is "Assessed Control of Terrain in Ukraine" (item
`9f04944a2fe84edab9da31750c2b15eb`), and its control polygons are embedded feature collections,
each stamped `pub_date` (2026-10-10 at diagnosis). ISW's own website blocks scripted requests;
the trail was found through ArcGIS's public catalogue search of ISW's organisation.

Why nothing flagged it:
- the frozen layer answered "unchanged", which looks healthy;
- the adapter only re-resolved the service name when the configured one *errored*;
- the builder accepted an ISW map of any age without marking the build degraded.

Consequence for the red layer, which is DeepState ∩ ISW: Russian gains DeepState showed after
Sep 29 landed in grey instead of red, because the frozen ISW map did not contain them.

### 2.2 The fix

- **Primary source: the web map.** `find_webmap()` searches ISW's organisation for a Web Map
  with that exact title, newest first, so a re-created item is found. The known item id is the
  fallback when the search fails. `fetch_webmap()` extracts two embedded layers:
  "Assessed Russian-Controlled Terrain", stored as provider `isw`, and "Assessed Russian
  Advances", stored as the new provider `isw_advances`.
- **Esri rings → GeoJSON.** Esri winds outer rings clockwise and holes counter-clockwise; each
  hole goes to the outer ring that contains it (`esri_polygon_to_geojson`). A hole is ground not
  under Russian control inside a controlled area, so it must not be filled in.
- **Change detection.**
  - The item's `modified` time is the cheap check: the 4 MB web map is downloaded only after ISW
    saved it again.
  - A re-save with identical polygons stores nothing (content hash in the version's meta).
  - Versions are named `wm-<modified>` and dated by `modified`, the instant ISW published that
    state.
- **Fallback: the hosted service, without rollback.** If the web map is unreachable, the old
  service path runs. It is dated by the service's own edit time and stored only when newer than
  what we hold, so a brief outage can never roll ISW back to the frozen Sep 29 map.
- **Staleness guard.** `build()` judges freshness by `valid_at` (the instant a layer depicts),
  not `fetched_at`. An upstream more than `UPSTREAM_STALE_HOURS` (72) older than the build marks
  it `degraded: "stale_upstream:<provider>"`. The build still uses that upstream; the map footer
  says e.g. "⚠ ISW map is from 29 Sep". `generation_meta` now carries `deepstate_valid_at` and
  `isw_valid_at`.

### 2.3 A wrinkle: ISW reclassifies

Compared with Sep 29, ISW's Oct 10 control layer was 83 km² *smaller*. All of that ground sits in
its "Assessed Russian Advances" layer (3,671 km² in total): ISW moved it from "controlled" to
"advanced into". That is not a Ukrainian gain. This is why the arrows (§3) are not built from
ISW's control layer, and why ISW's opinion of an arrow counts control and advances together.

ISW history in our data restarts from the first successful web map pull; the Sep 29 – Oct 10
gap cannot be recovered from this source.

## 3. Movement arrows

### 3.1 Which map is compared

**DeepState's own history**, not our red layer. The red layer is DeepState ∩ ISW plus claim
circles. Comparing it over time invents movement whenever one source updates (the intersection
shifts) or a claim circle expires (which looks like a Ukrainian advance). DeepState publishes
about daily: 11 versions between Sep 29 and Oct 8.

### 3.2 Per-version diffs (`app/services/front_movement.py`)

Each DeepState version is diffed against the version before it, **once**, and the changed
patches are stored in `frontline_changes`, dated by the version they appeared in.

- **Per version, not one comparison over the whole window.** A net comparison over two weeks
  cancels ground that changed hands twice. In the audit, the Udachne counterattack disappeared
  in a 14-day net comparison: Russia took the ground early in the window and Ukraine took it
  back later.
- **Two differences per version:** current minus previous gives the Russian gains, previous
  minus current the Ukrainian gains.
- **Noise filter.** A morphological opening (erode then dilate by `FRONT_CHANGE_OPEN_M`, 100 m)
  drops slivers thinner than ~200 m that a redrawn edge leaves behind. Patches under
  `FRONT_CHANGE_MIN_KM2` (0.05) are not stored. Calibration on the 10 real version pairs:
  1–2 solid patches per update, almost no slivers, so the filter barely bites.
- **Direction.** Each patch has edges on the old line (where the advance started) and on the new
  line (where it stopped). The start is the middle of the stretch of the previous version's
  boundary within 150 m of the patch. The bearing runs from there to the patch's point on
  surface, measured on the sphere. A pocket touching no old line starts from the nearest point
  of it. Under 100 m between the two points, there is no bearing (outline only).
- **Metric work in EPSG:3035** (ETRS89-LAEA), which is equal-area across Ukraine.
- **Self-healing.** `compute_missing_changes()` runs at the start of every `rebuild_frontline`
  tick, before the dirty check, and failures are logged without blocking the rebuild. Each
  version records what it was diffed against in `meta.changes.against`. A version is (re)diffed
  when that is missing or no longer its predecessor, so backfilled history fixes the version
  after it, and a fresh deploy diffs all existing history on its first tick.

### 3.3 Sectors (`movement_layer`, served by `/api/frontline`)

The window is `FRONT_MOVE_DAYS` (14) ending at the **frontline instant shown**: the snapshot's
`valid_at`, so time travel moves the window along and the cache stays consistent.

- Patches of one side within `FRONT_MOVE_CLUSTER_KM` (1.5 km) are one sector (`ST_ClusterDBSCAN`).
  Sectors under `FRONT_MOVE_MIN_KM2` (0.5) draw nothing.
- Per sector:
  - one `arrow` point feature: the bearing is the area-weighted vector mean of its patches'
    bearings, placed at the sector's point on surface;
  - one `outline` feature;
  - properties: area, patch count, first and last change, `recent` (within
    `FRONT_MOVE_RECENT_DAYS`, 7), and the nearest settlement of ≥ 500 people.
- **ISW's opinion**, from the latest ISW map at or before the window's end. `isw_share` is the
  part of the sector ISW shows the way the arrow says: Russian-held or advanced into
  (control ∪ advances) for a Russian arrow, neither for a Ukrainian one.
  - `agrees` at ≥ 60%;
  - `partly` at ≥ 20%;
  - `differs` below that;
  - `older` when ISW's map predates the sector's last change;
  - `none` when there is no ISW map.

  The tooltip states the share. A first version used a hard 50% cut-off. On deploy that called 5
  of 6 Russian sectors "different", although ISW showed 27–43% of most of them as "advanced
  into": ISW books fresh gains as advances before control. ISW's "infiltration areas" are not
  counted; Russian presence without control would stretch "agrees".
- A failure in the movement layer returns an empty layer; it never costs the reader the frontline.

### 3.4 Rendering (`app/static/app.js`)

- **Arrows:** small fixed-size SDF arrows (`MOVE_ARROW`), rotated by bearing with map
  alignment, so they read at every zoom. Red `LEAN_RU`, blue `LEAN_UA`, with a white halo so a
  red arrow stays visible on the red fill. Faded to 45% when older than a week. They sit beneath
  the event markers: the arrows are context, the reports are the content.
- **Outlines:** dashed, from zoom 8.
- **Tooltip:** on hover, or on tap for touch devices. Gives the area, the nearest settlement, the
  DeepState dates and ISW's opinion.
- **Toggle and legend:** "Front movement (14 days)" under Layers. The toggle and legend entry
  appear only once the API serves movement.

### 3.5 Data model

`frontline_changes` (migration `0013`): provider, `upstream_id` (the newer version) and
`previous_id`, both cascading; side; polygon; area; bearing; since; appeared_at. No backfill in
the migration — the first rebuild tick diffs existing history.

### 3.6 Dry run on live data (2026-10-11, rolled back)

- 11 versions diffed in 0.6 s, giving 12 patches and 7 sectors. The layer builds in 0.04 s.
- Russian advances point west to northwest (246°–327°) on the Dobropillia–Pokrovsk axis.
- A Ukrainian advance near Udachne points southeast (125°).
- Four daily patches near Zaliznychne (Oct 1–7, 22 km²) form one sector.

## 4. Knobs

| Knob | Default *(tune)* | Meaning |
|---|---|---|
| `FRONT_MOVE_DAYS` | 14 | window of changes drawn as arrows |
| `FRONT_MOVE_RECENT_DAYS` | 7 | younger changes draw solid, older ones faded |
| `FRONT_MOVE_CLUSTER_KM` | 1.5 | patches this close (same side) form one sector |
| `FRONT_MOVE_MIN_KM2` | 0.5 | smallest sector that draws |
| `FRONT_CHANGE_OPEN_M` | 100 | opening radius; drops slivers thinner than twice it |
| `FRONT_CHANGE_MIN_KM2` | 0.05 | smallest stored patch |

## 5. Limits and follow-ups

- **One source for the arrows.** DeepState is Ukrainian OSINT; the tooltip names it. An arrow
  can point into grey: DeepState shows a change that ISW has not (yet) confirmed.
- **Arrows show when the map changed, not when fighting happened.** DeepState publishes every
  1–3 days.
- **One arrow per sector.** A sector 20 km wide gets a single arrow in its middle. Several
  arrows along a wide sector are a possible follow-up.
- **Our own corroborated claims** (the small red circles) are not arrows. They could become
  dashed "reported, not yet on the maps" arrows later.
- **History depth.** Our DeepState history starts on Sep 29, so until Oct 13 the window covers
  less than 14 days. `scripts/backfill_history.py` can fetch earlier DeepState versions; the
  next rebuild tick diffs them automatically.
