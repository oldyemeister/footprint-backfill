# Pre-App Trajectory Reconstruction

This project reconstructs location history from before a tracking app was installed. It
extracts timestamps and GPS coordinates from geotagged photos, identifies plausible movement
between consecutive photos, optionally retrieves real route geometry from the Google Routes
API, and merges the reconstructed points into Footprint's native CSV export format.

The cutoff between the two eras is configurable. Data before the cutoff is reconstructed from
photos and classified as old; data at or after the cutoff comes from the existing Footprint
backup and is classified as new ground truth. Old/new remains a timestamp-based classification:
the final CSV does not add a source column because Footprint requires its exact 11-column schema.

## Why the pipeline is review-gated

Sparse photo endpoints cannot prove what happened between them. A large gap might represent a
drive, train trip, flight, stale camera GPS fix, or simply a long period without photos. The
pipeline therefore separates analysis from paid API access and final output:

1. **`analyze`** extracts photo EXIF, resolves timezones from GPS coordinates, learns motion
   thresholds and point density from post-install app data, and writes review files. It makes no
   Routes API calls.
2. **`fetch`** reads only human-approved route segments and retrieves route polylines. It saves
   progress after every request, reuses cached successes when resumed, and enforces a local API
   call budget.
3. **`finalize`** runs only after review is resolved and every approved route is available. It
   interpolates points, merges them with the backup, removes near-duplicates, sorts by
   `dataTime`, and recomputes distance across the complete sequence.

Flights use great-circle interpolation rather than a fabricated road route. Routine short
TRANSIT no-route responses can retry once as BICYCLE when the reviewed policy allows it;
authentication, billing, quota, network, and malformed-response failures remain hard stops.
Before a BICYCLE fallback is accepted, its route distance and duration are compared with the
photo endpoints. A fallback exceeding 2× either the straight-line distance or the photo-to-photo
time gap is retained in the private cache for audit but excluded from final interpolation.

## Setup

Python 3.11 or newer is recommended.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Enable the **Routes API** in a Google Cloud project with billing configured, then create and
restrict an API key. Store it in your shell environment—not in this repository:

```bash
export GOOGLE_ROUTES_API_KEY="your-key-here"
```

For persistent local setup, place that export in your shell profile. You may instead store it in
an ignored `.env` file, but you must explicitly source that file before running the script.
Never paste the real key into source files, commands committed to Git, reports, or examples.

The default private inputs are:

- `photos/`: geotagged source photos.
- `data/source/backUpData-all-before-reconstruction-2026.csv`: existing Footprint export.

Both paths are excluded by `.gitignore` because they contain personal location history.

## Running the pipeline

Create the review checkpoint without making paid API calls:

```bash
.venv/bin/python footprint_reconstruct.py analyze
```

Multiple year folders can be analyzed together without copying personal photos:

```bash
.venv/bin/python footprint_reconstruct.py analyze \
  --photos photos2024 photos2025 photos2026 \
  --ground-only-review
```

`--ground-only-review` forces known flights, impossible jumps, and unsafe ambiguous gaps to
`skip`; it does not auto-approve unreviewed land routes.

Review `outputs/review/interpolation_review.csv` and
`outputs/review/timezone_review.csv`. Every pending decision must be explicitly approved or
skipped. Regenerate the human-readable report after edits:

```bash
.venv/bin/python footprint_reconstruct.py refresh-report
```

The analyzer also reads the private `outputs/review/trajectory_feedback.json` registry. Durable
decisions are matched by the origin/destination photo basenames plus local day, so they survive
segment-hash changes. Explicit feedback is applied after heuristics and copied manifest choices.
The registry stores day context, stable overrides, recurring failure policy, and review outcomes;
the report summarizes override rates by predicted classification and confidence. It contains
private travel context and is ignored by Git.

All tunable algorithm policy lives in the versioned `thresholds.json`: GPS-fix freshness,
classification distances/times, TRANSIT→BICYCLE radius and plausibility ratios, flight sampling,
the 80% warning fraction, and landmark tolerances. Every stage accepts `--thresholds` when an
alternate reviewed config is needed. Per-run `--max-api-calls` remains an explicit command-line
authorization and is intentionally not stored as an algorithm threshold.

One review-only class, `possible_drive_with_dwell`, catches 2+ km movements whose endpoint
average looks like walking because parking, sightseeing, or photography occupied most of the
gap. It never authorizes a route call by itself. Confirmed filename rules can resolve known car
legs; genuine hikes remain pending for human review.

Fetch approved routes with a self-enforced cumulative call limit:

```bash
.venv/bin/python footprint_reconstruct.py fetch --max-api-calls 100
```

At roughly 80% of the limit, fetching pauses and saves all completed work. After reviewing the
checkpoint report, explicitly resume with:

```bash
.venv/bin/python footprint_reconstruct.py fetch \
  --max-api-calls 100 \
  --acknowledge-80-percent
```

`--max-api-calls` is cumulative for the persisted progress file, not a fresh allowance on every
invocation. When the limit is reached, the program immediately stops issuing requests, saves
partial progress, and reports how many routes remain. Raising the limit is an explicit operator
decision. The local safeguard complements, but does not replace, Google Cloud billing budgets
and quota alerts.

After all routes are cached and review gates pass, write the final private backup:

```bash
.venv/bin/python footprint_reconstruct.py finalize
```

To rebuild old history from scratch instead of inheriting any pre-cutoff rows embedded in a
newer backup, add `--discard-backup-before-cutoff`. For an explicitly non-final checkpoint,
`--allow-pending-as-skip` can produce a valid CSV while reporting how many unreviewed ground
segments were omitted; a completed final run still requires resolving those pending decisions.

The default result is `outputs/final/backup-data_updated.csv`. All files under `outputs/` are
private and ignored by Git.

To create a WGS84 version that retains ground-route reconstruction but omits approved flight
interpolation before the app cutoff, use the Python/CLI boolean toggle:

```bash
.venv/bin/python footprint_reconstruct.py finalize \
  --no-include-flights \
  --output outputs/work/footprint-ground-only.csv \
  --report outputs/work/footprint-ground-only-report.md
```

Use `--include-flights` to switch flight interpolation back on (it is the default). In the
ground-only version, photo anchors at either side of a flight remain factual points, but the
great-circle points between them are omitted. This toggle affects only approved reconstructed
flights; it does not delete app-recorded rows or ground transport.

If the input is an already reconstructed CSV that contains legacy dense flight rows, filter its
complete reviewed flight windows instead:

```bash
.venv/bin/python footprint_filter_flights.py \
  --input path/to/reconstructed-input.csv \
  --manifest outputs/runs/2026-08-22-three-year-ground-only/interpolation_review.csv \
  --state outputs/runs/2026-08-22-three-year-ground-only/reconstruction_state.json \
  --flight-decisions outputs/archive/diagnostics-2026-08-21/flight_decisions_2024_2026.json \
  --benchmark data/benchmarks/backUpData-all-correct-latest.csv \
  --benchmark-from 2026-01-01T00:00:00+08:00 \
  --no-include-flights \
  --break-long-jumps-meters 100000 \
  --output outputs/work/footprint-no-flight-before-May29.csv
```

`footprint_filter_flights.py` also has the Python-level `DEFAULT_INCLUDE_FLIGHTS` switch. It removes
rows strictly inside reviewed pre-May-29 flight windows and retains factual endpoint photos.
Filename-pair decisions add flight cases missed by the speed classifier. It preserves retained
ground-route fields instead of recomputing a huge arrival distance, and marks flight arrivals as
discontinuities (`distance=0`, `speed=-1`, `heading=0`). Since Footprint CSV has no track-break
field, a generic map tool that blindly joins every consecutive record can still draw a straight
endpoint-to-endpoint line; that line does not mean flight trajectory samples remain in the file.

`data/benchmarks/backUpData-all-correct-latest.csv` is used as the private formatting benchmark: exact 11-column
field order, integer identifiers/timestamps, and six decimal places for coordinate and motion
values. `--benchmark` with `--benchmark-from` can replace a bounded old-era interval with these
known-good rows before filtering. The current ground-only build uses its January 2026 through
pre-cutoff rows verbatim outside reviewed flight windows, then sorts the complete result.

### Optional Amap/China-region display export

Keep the canonical merged CSV in WGS84. To make a separate visualization copy for Amap or
mainland-China Apple Maps basemaps, run:

```bash
.venv/bin/python footprint_export_amap.py \
  --input outputs/final/current/footprint-full.csv \
  --output outputs/final/display/footprint-amap.csv
```

This converts only rows classified as mainland China from WGS84 to GCJ-02. It does not modify
the canonical file, and it is not a correction to the underlying trajectory: the display copy
only compensates for the coordinate system used by those basemaps. Do not feed the display copy
back into the reconstruction pipeline or treat it as a GPS-standard archive.

Run the test suite with:

```bash
.venv/bin/python -m unittest -v
```

Audit cached and finalized route continuity without making API calls:

```bash
.venv/bin/python footprint_audit_routes.py --country JP
```

### Surgical photo/walking repair

Keep a known-good CSV immutable while restoring protected photo anchors and reviewing walking
detail by GPS-local date:

```bash
.venv/bin/python footprint_repair.py analyze \
  --base outputs/final/current/backUpData-all.csv \
  --walking-date 2026-05-11
```

This writes a private `walking_review.csv`, `anchor_review.csv`, API-free report, state, and
WGS84 GeoJSON preview under `outputs/runs/2026-08-22-photo-walking-repair/`. Repeat
`--walking-date`, or use an inclusive `--walking-date-range START:END`. Dates outside the
selection receive factual photo anchors only and cause no walking calls.

Resolve every `pending` walking action and anchor decision before fetching. Then use the same
active budget controls as the main pipeline:

```bash
.venv/bin/python footprint_repair.py fetch --max-api-calls 20
.venv/bin/python footprint_repair.py fetch \
  --max-api-calls 20 --acknowledge-80-percent
```

WALK responses are checked per leg. A leg is excluded when its route distance exceeds 2× its
straight distance or its route duration exceeds 2× the factual photo gap. The paid response is
cached, its photo anchors remain, and no BICYCLE/DRIVE fallback is attempted. Routine no-route
responses are handled the same way.

After all approved batches are cached, write the full export and WGS84 audit:

```bash
.venv/bin/python footprint_repair.py finalize
```

This writes `outputs/final/current/footprint-full.csv` while leaving the canonical
`outputs/final/current/backUpData-all.csv` source unchanged. Cached Daikoku and Banff DRIVE repairs
require no new API calls, and every post-cutoff app row must pass exact-equality validation.

The audit re-decodes retained raw polylines, checks geometry and resampling gaps, examines backup
dedup positions, verifies fallback-cache isolation, and attributes visible final-output jumps to
their reviewed segments. Older cache entries created before raw-response retention are reported
as unverifiable warnings rather than silently treated as successful re-decodes.

For a concrete mainland-China datum check, compare cached interior vertices with nearby
OpenStreetMap WGS84 road geometry (public Overpass, no Google call):

```bash
.venv/bin/python footprint_compare_osm.py SEGMENT_ID \
  --samples 3 --radius-meters 600 --individual-queries
```

The resulting private audit JSON gates the finalizer's CN→CN interior conversion. A failed or
inconclusive OSM comparison never enables a coordinate shift.

Run the offline landmark/datum regression fixture whenever coordinate conversion or route
geometry logic changes:

```bash
.venv/bin/python footprint_landmark_regression.py
```

The real fixture is private and ignored at `data/benchmarks/footprint-landmarks.json`; a synthetic
schema example is committed at `examples/footprint_landmark_regression.example.json`. The existing fixture
contains the quantitatively verified Tank Shanghai WGS84/Amap control measurements. Only one
independently verified landmark currently exists, so the runner reports the fixture as incomplete
until two more user-reviewed landmarks are added—it never manufactures reference coordinates.

Route fetch reports batch recurring failures by region, requested mode, and failure type. Routine
short TRANSIT misses use the reviewed fallback policy and appear as one grouped review item;
authentication, billing, quota, network, and malformed-response failures still stop immediately.

## Useful options

Use `--help` on any stage for path overrides. Important options include:

- `--app-start`: old/new cutoff as an ISO-8601 timestamp with offset.
- `--backup`: source Footprint CSV path.
- `--photos`: source photo directory for `analyze`.
- `--max-api-calls`: absolute cumulative request ceiling for `fetch`.
- `--acknowledge-80-percent`: confirms review of the 80% checkpoint.
- `--duplicate-seconds` and `--duplicate-meters`: final merge deduplication tolerances.
- `--thresholds`: alternate single policy-config path (default `thresholds.json`).

The API key environment variable is **`GOOGLE_ROUTES_API_KEY`**.

## Known limitations

- Photo-gap analysis observes only endpoints. It can miss a fast trip occurring in the middle
  of a long gap whose endpoint-average speed is low.
- Historical Google TRANSIT routing is available only for a limited recent window (roughly
  seven days). Old transit segments therefore use a current valid departure time as a route
  geometry approximation; schedules and services may differ from the historical trip.
- A photo may contain a stale GPS fix or a camera clock with an outdated timezone. These cases
  require human review; GPS-derived timezone can be selected over embedded EXIF offset.
- Route geometry shows a plausible path between photo anchors, not proof of the exact path or
  departure time taken.
- Great-circle interpolation approximates flight geometry but cannot infer airports, takeoff,
  landing, holding patterns, or the exact flight schedule.
- Routes API availability, supported travel modes, pricing, quotas, and response behavior are
  controlled by Google and may change.

### Flight and mainland-China geometry

Approved flights are sampled directly on a spherical great-circle using SLERP. Density is based
on an assumed 850 km/h cruise speed at 30-minute intervals (about 425 km), bounded to 3–63
generated intermediate points per flight.

For mainland-China routes, do not infer the route-network datum from echoed endpoints. The
Shanghai→PVG verification showed that Google retained supplied WGS84 endpoint vertices while its
interior route network aligned with OSM only after GCJ-02→WGS84 conversion. The finalizer therefore
requires a decisive OSM comparison, converts only interior vertices for CN→CN routes, and leaves
the first/last cached vertices and photo anchors untouched. Plotting WGS84 CSV points directly on
mainland-China Amap or Apple Maps tiles can independently produce a visual datum offset.
Google's [Routes coverage](https://developers.google.com/maps/documentation/routes/coverage) and
[polyline documentation](https://developers.google.com/maps/documentation/routes/traffic_on_polylines)
describe coverage and encoding but do not declare a China-specific output datum. The offline
conversion implementation follows [EvilTransform](https://github.com/googollee/eviltransform).

## Privacy and publishing

Do not commit photos, raw EXIF exports, trajectory CSVs, review files, generated reports, cached
API responses, or credentials. The supplied `.gitignore` excludes these categories. Before any
push, inspect both `git status --short` and `git diff --cached --name-only`, and scan staged text
for credentials and real coordinates. Public examples must use synthetic coordinates and
timestamps.

# footprint-backfill
