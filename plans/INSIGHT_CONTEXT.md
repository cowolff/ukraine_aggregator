# Insight context — fewer duplicate syntheses, less map clutter, more context, new patterns

Status: **Phases 1 and 2 implemented and deployed** (2026-10-11). Phases 3–4 are design only. Numbers marked *(tune)*
are starting points, not measurements. Builds on `plans/SYNTHESIS.md`.

## 1. Problem

Synthesis (`plans/SYNTHESIS.md`) fires when ≥3 distinct sources report same-type events within
3 km inside a rolling 24 h window. Four complaints with it:

1. **The same event is covered several times.** New reports at the same place produce new
   syntheses instead of updating the existing one.
2. **No wider context.** The model sees only the cluster's members, never what happened at that
   place in the hours or days before, nor our own earlier syntheses.
3. **One pattern only.** The only trigger is a spatial concentration. Anything that isn't one
   (a strike wave across cities, an escalation in one oblast, a series of hits on one kind of
   target) is never written up.
4. **Map clutter.** A synthesized report adds a row to the rail, but every member keeps its own
   marker, so the map still shows the pile the synthesis already merged.

The first idea was an agent: keep the trigger, but give the model tools to browse earlier news,
earlier syntheses and a BM25 search. That was rejected for the model we run (§3). An audit of
the live database showed most of the duplication is a clustering problem anyway (§2).

## 2. Audit of the live database (2026-10-11)

100 finished syntheses (`llm_status = 'done'`), 29 Sep – 11 Oct.

| Mechanism | Size | Example |
|---|---|---|
| **One article feeds several city clusters.** Articles naming 2–5 places pass the digest guard (`> CLAIM_MAX_LOCATIONS` = 5) and join every place's cluster. The member text was the article-level summary, so each city's synthesis retold the whole nationwide wave. | 78 of 100 reports share ≥1 news item with another report. 139 items feed 2–5 reports. All 138 such report pairs are *different place, same type*. | "Russian drones strike Dnipro telecom hub; Kyiv bridge and Sumy warehouse…" |
| **One incident, two event types.** Extraction labels the same strike `deep_strike` in some outlets and `shelling` in others. Clusters never mixed types. | 21 same-place pairs with overlapping windows, across 12 places | Kramatorsk bus attack (#542/#543), Kremenchuk (#430/#438), Solomianka school (#24/#98) |
| **Week-long city clusters.** 1,041 of 1,044 member events are gazetteer (city-centre) matches, so "within 3 km" means "same city". The join window slid with every new member, so a city under daily attack kept one report open for days. | 6 reports spanned > 4 days, averaging 80 members | Kyiv #7: 29 Sep – 6 Oct, 191 members, of which the prompt showed 12 |
| **Same place, next burst.** Same place and type, the new report starting within 72 h of the previous one ending. | 29 pairs | Mostly real new incidents (daily strikes on Sumy and Kharkiv). Missing context, not duplication. |
| **Geocoder mismatch.** | 1 case seen | The Pryluky mass strike produced 4 reports, two placed at "Pryluzhzhia", ~120 km away. Spatial clustering cannot catch this. |

Search corpus, last 14 days: 2,679 war-relevant items (~190/day), all with English text
(translated, or English originals). 658 of them (25%) have no placed event, so spatial queries
never see them. `news_items` is 21 MB in total.

The SQL for the two headline numbers is in the appendix, for re-measuring after each phase.

## 3. Decisions

- **No free agent loop.** The model is Qwen3.5 9B behind vLLM/LiteLLM with a 16k context.
  - A multi-turn tool loop re-sends its history every turn. System prompt + tool schemas
    (~1.2k tokens), 12 members (~2k), ~0.8k per tool result and the 2k output reserve reach the
    limit after 4–5 rounds, and `fit_batch` drops members first.
  - 9B models are unreliable at multi-step tool use: repeated searches, stopping after one call,
    or never stopping.
  - Trust-relevant decisions in this codebase are deterministic and auditable (credibility,
    perspective labels). "Same event or not" should be a single recorded judgement, not the
    side effect of a tool trace.
  - Tool results would carry raw Telegram text into public output (prompt injection).
- **Deterministic first.** Fix what clustering gets wrong in code (Phase 1). Retrieval is
  code-assembled with a fixed token budget (Phase 3). The model makes narrow, schema-constrained
  judgements and writes prose.
- **Structured output via `json_schema`.** New calls use `response_format: {"type":
  "json_schema", …}` (vLLM guided decoding) instead of `json_object`, so enum labels and report
  ids cannot come back malformed. No tool-calling parser is needed.
- **Postgres full-text search, no embeddings.** No embedding model is available, and the corpus
  is small. A generated English `tsvector` with a GIN index and `ts_rank_cd` is enough; true BM25
  (ParadeDB) would mean replacing the PostGIS image for little gain. The vocabulary gap
  ("Shahed" vs "drone") is closed by a small synonym list for strike terms, later by
  model-written queries (Phase 4).

## 4. Phase 1 — clustering fixes (implemented)

No LLM calls added, no migration. All in `app/services/synthesis.py` and
`celery_worker/tasks/synthesize.py`.

### 4.1 Place-specific member text

`_member_reports` feeds each member's **location summary** (`extracted_events.summary_en`, written
by the summary stage per place name) and falls back to the item summary, then the body. The
location summary was populated for 98.7% of member events from multi-place articles. The Dnipro
synthesis now sees only what an article says happened in Dnipro.

`SYNTHESIS_PROMPT` gains one rule: write about the given place only, and leave out strikes
elsewhere that a report's title also mentions.

### 4.2 Event-type families

`TYPE_FAMILIES = (("deep_strike", "shelling"),)`. An event joins an open report of any type in its
family. The report's `event_type` follows the majority of its non-evidence members (ties keep the
current type, so a report does not flip back and forth). This was the "cross-type merging" item
deferred in `plans/SYNTHESIS.md` §9.

`frontline_claim` + `frontline_advance` is the obvious next family, but the audit found only 2
such pairs, so it waits for more evidence.

### 4.3 Span cap

`SYNTH_MAX_SPAN_HOURS` (36 *(tune)*): an event joins a report only if the report's span
(first to last member, including the new event) stays within the cap. Otherwise it founds a new
report.

- 36 h covers a single incident's reporting tail (Kramatorsk: 26 h) and ends the week-long city
  clusters.
- A longer tail splits (Pryluky ran 49 h). Phase 3 links the halves as a follow-up.
- No cap ≥ 24 h can separate two nightly waves on one city by time alone. That needs the text
  comparison in Phase 3.

Two supporting changes:
- **In-pass window update.** A join now widens the report's `first_reported_at` /
  `last_reported_at` immediately. Before, they were only recomputed at the end of the pass, so a
  backfill pass checked every event against the founding event's timestamp alone.
- **Time tie-break.** With city-centre geocoding, several open reports of one family can sit at
  distance 0. The join probe now prefers, after distance, the report whose time window is
  closest to the event.

### 4.4 Knobs

| Knob | Default *(tune)* | Meaning |
|---|---|---|
| `SYNTH_MAX_SPAN_HOURS` | 36 | maximum first-to-last member span of one report |

Existing reports are not re-clustered. The fixes apply to events clustered from now on; the
week-long reports already in the database close by themselves.

## 5. Phase 2 — one map marker per synthesized report (implemented)

As-built deltas from the design below:

- **"Published" means "has a synthesis text"** (`headline_en IS NOT NULL`), not
  `llm_status = 'done'`. A report being re-synthesized keeps its previous text; under the old rule
  it dropped off the rail, and would now also have handed its markers back to the map, for the
  minutes the refresh sat in the queue. `served_report_clause()` in `app/services/synthesis.py`
  is shared by `/api/synthesis` and `/api/events`. This changes the rail too, for the better.
- **No source-count label on the marker.** The base map style has no glyph server, so symbol
  layers cannot draw text. The ring's size grows with the source count instead (like a cluster's
  with its count), and the tooltip and popup state the number.
- **Saved members:** a report whose member the reader saved gets a yellow ring ("saved = yellow,
  always", `plans/MAP_SYMBOLS.md` §1).
- **Stacks of reports:** city-centre geocoding puts several reports on one point (Kyiv had 4).
  Larger rings draw underneath smaller ones, the tooltip names the stack ("4 synthesized reports
  here") instead of its top item, and the pager opens on the best-sourced report.
- **Member popups** carry an "↩ synthesis" button back to the report.
- **Live result** after deploying: in a Kyiv viewport, 51 markers drawn instead of 143
  (7 report markers standing in for 104 members).

### 5.1 Goal

When several sources at one place have been merged into a synthesized report, their individual
markers give way to **one marker for the report**, placed at the most accurate point its members
offer. The members stay one click away.

This reverses a deferral in `plans/SYNTHESIS.md` §9 ("a second marker double-counts"): the report
marker *replaces* its members' markers instead of adding to them, so nothing is counted twice.

Measured on the live data, default 72 h window ending at the newest event:

| Area | Markers today | With collapse |
|---|---|---|
| Kyiv | 97 | 13 |
| Zaporizhzhia | 54 | 10 |
| Kramatorsk | 35 | 10 |
| All of Ukraine | 1,064 | 834 (−22%) |

The effect is concentrated where the stacks are. At the country-wide default view the map is
still server-clustered (`EVENTS_CLUSTER_THRESHOLD` = 500), so the change shows when zoomed in.

### 5.2 Which reports collapse their members

A report collapses its members **exactly when the rail would show it**: it has a synthesis text,
is `visible`, is not blacked out, and its `last_reported_at` is inside the map's time window. That is the
`/api/synthesis` predicate, so rail and map always agree. Clusters below the source threshold, or
armed but not yet synthesized, keep their individual markers.

During time travel, a report whose last member is after the scrubbed instant doesn't exist yet at
that moment, so its members show individually. This also keeps a summary written from later
reports off an earlier map.

**Invariant: no marker disappears unless the report marker stands in for it.** Whenever the report
is not shown, its members render exactly as today. The report steps aside when:

- **a perspective filter is active**: a cross-source report matches no single perspective (the
  rail already applies this rule);
- **the saved-only shortlist is on**: shortlist keys are news items;
- **the type filter excludes the report's type**: members that pass the filter render
  individually;
- **the report's point is inside an active blackout zone**: the report is withheld. Members inside
  the zone stay masked as today and the rest render individually.

### 5.3 Placement: the most accurate member point

`geom` (the running centroid) stays as it is, because the clustering join radius is measured from
it. A new `display_geom` is computed in `_recompute` as the point of the best-ranked member:

1. explicit coordinates in the text (`coord_source = 'explicit_coords'`). A geolocation proof with
   coordinates lands here naturally;
2. gazetteer matches with `geo_meta.resolution = 'hinted'`, smallest `population` first. A district
   or village point is tighter than a city centre (Solomianka district, 288k, against Kyiv,
   2.95M);
3. other gazetteer matches (`fallback`, `countrywide`).

Ties go to the lower source tier, then to the point the most members share. All members lie within
the join radius of the report, so a mismatched village 100 km away can never win.
`display_meta` records the winning member and its precision class (`explicit` / `settlement` /
`city`), so the popup can say "placed at explicit coordinates reported by Suspilne".

Expectation: only 10 of the 100 audited reports had a finer point than the city centre (3 with
explicit coordinates, 7 with a smaller gazetteer match). Today the marker mostly lands on the same
city centre as the stack it replaces. The ranking costs little and improves as geocoding does.

### 5.4 API

**`/api/events`, point mode:**

- Events belonging to a collapsing report get a `synth_id` property. They are **tagged, not
  removed**, because:
  - the report popup can page into its members from data already loaded;
  - the saved-only shortlist filters in the browser and needs the members;
  - a "show individual reports" toggle costs no refetch.
- One extra feature per collapsing report inside the bbox:
  - `kind: "synthesis"`, with the display point as its geometry;
  - properties `synth_id`, `event_type`, `headline`, `verdict`, `sources`, `classes`,
    `member_count`, `last_reported_at`;
  - `lean`, from `side_lean()` over the member perspectives, the same function clusters use.

  The payload grows only by these features.
- Perspective filter active: no report features and no tags. A report whose type is filtered out
  emits nothing and tags nothing.

**`/api/events`, cluster mode:**

- Clusters themselves are unchanged. They keep counting individual reports by source, because the
  lean statistic needs them.
- The point/cluster threshold compares the **collapsed** count (events − collapsed members + report
  markers), so views switch to point mode sooner.
- `meta` gains `synthesized` and `collapsed`. The status line reads e.g. "834 markers (1,064
  reports, 32 syntheses)".

**Caching:** event responses now depend on synthesis state. The clustering and synthesize tasks
invalidate `api:events` alongside `api:synthesis` whenever a report starts or stops being served,
or its display point moves.

**`/api/synthesis`** gains `point` (the display point). `centroid` stays for compatibility. The
blackout mask checks both points, and either one inside an active zone withholds the report.

### 5.5 Rendering

A new `synth-icons` layer sits above the event layers. The encoding extends the channel budget in
`plans/MAP_SYMBOLS.md` §1:

- **Shape** = the report's event type, at ~1.4× the member size;
- **Ring** (halo plus outline) = "pipeline synthesis, not a source's report";
- **Colour** = lean on the cluster's diverging scale. A report is an aggregate like a cluster, so
  it is coloured by lean rather than by one perspective;
- **Label** = number of distinct sources.

The verdict is not encoded on the marker in v1, because the channels above are already spoken for.
The hover tooltip shows it ("◐ Corroborated — 5 sources, 2 perspectives" plus the headline), and
so does the popup. Ring style by verdict is an option for later. The legend gets one row for the
ringed marker.

### 5.6 Interaction

- **Click** opens a synthesis popup with the rail row's content: badge, headline, summary and
  disagreements. Under "Based on N reports", each member opens its normal event popup, built from
  the tagged features already loaded, with the existing ‹ › pager across members.
- **Stacks:** `onEventClick` collects features under the click across both layers, sorts
  synthesis features first, and the existing pager steps through syntheses and the remaining
  individual reports.
- **Member positions:** while a synthesis popup is open, members whose own point differs from the
  display point show as small dots with thin legs to the marker, so precise positions aren't lost.
  This is optional, since it is rare today (§5.3).
- **Rail "Show on map"** flies to `point` instead of `centroid` and opens the synthesis popup.
- **Toggle:** "Show individual reports" in the Filters panel turns collapsing off in the browser.
  It is remembered per browser like the panel state (`plans/DEVIATIONS.md` §39).

### 5.7 Data model

`display_geom` (nullable `POINT`, 4326) and `display_meta` (JSON) on `synthesized_reports`,
migration `0012`. The migration backfills both for existing reports with the same ranking in SQL,
because closed reports are never recomputed. Readers use `COALESCE(display_geom, geom)`.

### 5.8 Tests

- **Placement:** explicit coordinates beat gazetteer matches; a smaller hinted match beats the city
  centre; `fallback` loses to `hinted`; the tier tie-break.
- **`/api/events`:**
  - a served report yields tagged members plus one report feature;
  - pending, hidden and blacked-out reports collapse nothing;
  - a perspective filter turns collapsing off;
  - a type filter that excludes the report's type turns collapsing off;
  - a historical `to` before `last_reported_at` turns collapsing off;
  - the cluster threshold uses the collapsed count;
  - a synthesis change invalidates the events cache.
- **`/api/synthesis`:** returns `point`; the blackout mask applies to it.

### 5.9 Order of work

Migration and placement → API tagging and report features → layer, tooltip and popup → rail
fly-to → legend and toggle. Each step lands green on its own; until the layer exists, the tags are
inert.

## 6. Phase 3 — context pack and continuity (design)

### 6.1 Trigger

When a report arms (or re-arms), and before the synthesis call.

### 6.2 Context pack, assembled in code

Hard budget ~1.5k tokens *(tune)*, filled in this order:

1. **Earlier syntheses for the place:** up to 5 from the last 7 days within ~15 km — date,
   headline, verdict.
2. **Activity counts from SQL:** events per type at the place over 7 days against a 14-day
   baseline ("strikes: 14 this week, 4/week usual"). The model never counts.
3. **Text-search hits:** top 5 items country-wide from the last 48 h, excluding the report's own
   members. The query is built from the place name (with `pg_trgm` variants: Kupiansk /
   Kupyansk / Купянськ) plus the members' most distinctive terms. This reaches unplaced items and
   catches geocoder mismatches like Pryluzhzhia.

**Search index:** a generated `tsvector` over `COALESCE(title_en, title)` and
`COALESCE(summary_en, body_en, body)` with the `english` config, GIN-indexed, restricted to
war-relevant items. Migration `0014`.

### 6.3 Continuity check — one classification call, only when there is a candidate

A candidate is an earlier report for the same place within 72 h, or a search hit that is a member
of another report. The call is schema-constrained:

```json
{"relation": "duplicate" | "follow_up" | "new", "report_id": 123 | null, "reason": "…"}
```

- `duplicate`: move the members into the earlier report, reopen it, re-arm it. The new report is
  deleted.
- `follow_up`: keep the new report and set `continues_report_id`. The synthesis prompt gets the
  earlier headline and summary and is asked what is new.
- `new`: proceed as today.

The `reason` is stored on the report for the admin page, like `cred_meta` for the verdict.

### 6.4 Synthesis call

The context pack goes in as a separate, labelled input. The output gains a `context` field
(1–2 sentences, stored as `context_en`). `summary` stays strictly member-derived, which keeps the
"only what the reports say" rule intact and makes context errors visible instead of mixed in.

Budget per report: ~0.6k system + ~2k members + ~1.5k pack + 2k output reserve ≈ 6k of 16k.
Synthesis batch size drops to 1.

### 6.5 Data model

`continues_report_id` (nullable self-FK), `relation_reason`, `context_en` on
`synthesized_reports`. Migration `0014`, together with the search index.

## 7. Phase 4 — new pattern types (design)

A separate `Insight` type with deterministic triggers. The model writes up a finding that SQL has
already made, must cite event ids, and code rejects output whose citations don't exist or don't
belong to the finding.

1. **Strike waves.** Items shared by ≥3 place clusters within one night are the signature of a
   nationwide mass strike — the mechanism behind the top audit finding. An insight links the
   per-city syntheses and tells the national story once.
2. **Rate anomalies.** Events per oblast or direction and type against a 14-day baseline.
3. **Target series.** Strikes on the same target category (energy, rail, airfields) across
   places. Needs a target tag at extraction.

This is also where model-written search queries fit: one bounded call returns up to 3 queries,
code runs them and appends the hits. These jobs run every few hours, so latency doesn't matter.

## 8. Deferred and open

- `frontline_claim` + `frontline_advance` family (§4.2).
- The "Pryluzhzhia" mismatch is a gazetteer problem; Phase 3 only works around it.
- Multi-place articles still count toward arming a city's cluster. With place-specific text they
  no longer distort its content, but a city mentioned only in roundups can still arm. Possible
  knob: such items join but don't count toward `SYNTH_MIN_SOURCES`.
- Re-clustering history with the Phase 1 rules (would need deleting and rebuilding reports in a
  window, re-spending synthesis calls).

## Appendix — re-measurement SQL

```sql
-- Finished reports sharing ≥1 news item with another finished report (audit: 78 of 100)
WITH m AS (
  SELECT DISTINCT r.id rid, e.news_item_id nid
  FROM synthesized_reports r JOIN synthesis_members sm ON sm.report_id = r.id
  JOIN extracted_events e ON e.id = sm.event_id WHERE r.llm_status = 'done'
)
SELECT count(DISTINCT a.rid) FROM m a JOIN m b ON a.nid = b.nid AND a.rid <> b.rid;

-- deep_strike/shelling twins: same place, overlapping windows (audit: 21)
SELECT count(*) FROM synthesized_reports a JOIN synthesized_reports b ON a.id < b.id
WHERE a.llm_status = 'done' AND b.llm_status = 'done'
  AND COALESCE(a.gazetteer_id::text, a.place_name) = COALESCE(b.gazetteer_id::text, b.place_name)
  AND ARRAY[a.event_type, b.event_type] @> ARRAY['deep_strike', 'shelling']
  AND a.first_reported_at <= b.last_reported_at AND b.first_reported_at <= a.last_reported_at;
```

Note that the shared-item number measures cross-place reuse of the same article. Phase 1 does
not stop that reuse (§8); it stops the reuse from shaping the text. Judge Phase 1 by the twin
count, report spans, and by reading headlines.
