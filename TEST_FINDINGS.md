# Public regression findings

All examples in this document and the public test suite use synthetic coordinates, filenames,
and timestamps. Private photos, trajectory exports, route responses, and landmark measurements
are intentionally excluded.

## Route visualization

- A rejected WALK leg must be represented as unconnected points, never a line between its photo
  anchors.
- A TRANSIT batch with no route must also be points-only. Drawing a `LineString` here creates a
  false straight return path on a map.
- Adjacent accepted WALK legs remain separate `LineString` features. They may share a factual
  endpoint, but the exporter does not combine them across an unverified gap.

## Route plausibility

- Exactly 2× the straight-line distance or photo-gap duration is accepted.
- Anything greater than 2× either measure is excluded.
- TRANSIT→BICYCLE fallback is allowed at distances up to and including 10,000 meters.
- A 10,001-meter TRANSIT no-route response does not silently fall back to BICYCLE; it retains the
  diagnostic response and stops for review.

## API budget behavior

- The 80% checkpoint rounds upward. With an 11-call limit, the pipeline pauses after call 9
  (`ceil(11 × 0.8)`), preserving every completed response.
- The hard limit is cumulative in the progress file, and completed cached routes are not fetched
  again when a run resumes.

## Coordinate handling

- Public GCJ-02 tests use synthetic mainland-China coordinates.
- Route endpoints remain unchanged during interior-only conversion.
- The private landmark fixture remains ignored under `data/benchmarks/`; only a synthetic fixture
  schema is published.
