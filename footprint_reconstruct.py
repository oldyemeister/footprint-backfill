#!/usr/bin/env python3
"""Review-gated reconstruction of pre-Footprint trajectories from photo GPS data."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import statistics
import sys
import tempfile
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from functools import cache
from pathlib import Path
from zoneinfo import ZoneInfo

from footprint_convert import (
    FIELDS,
    convert_photos,
    extract_exif,
    finite_float,
    get_tag,
    haversine,
    load_backup,
    parse_app_start,
    parse_local_datetime,
    photo_files,
    recompute_distances,
    remove_backup_duplicates,
    write_output,
)

DEFAULT_BACKUP = Path("data/source/backUpData-all-before-reconstruction-2026.csv")
DEFAULT_CUTOFF = "2026-05-29T00:00:00+08:00"
OUTPUTS = Path("outputs")
MANIFEST_FIELDS = [
    "segment_id", "local_day", "origin_file", "destination_file",
    "origin_time_utc", "destination_time_utc", "origin_local_time",
    "destination_local_time", "origin_timezone", "destination_timezone",
    "origin_latitude", "origin_longitude", "destination_latitude",
    "destination_longitude", "gap_seconds", "distance_meters",
    "implied_speed_kmh", "ocean_fraction", "origin_country",
    "destination_country", "classification", "confidence", "reason",
    "proposed_mode", "action", "review_notes",
]
TIMEZONE_REVIEW_FIELDS = [
    "file", "wall_time", "latitude", "longitude", "gps_timezone",
    "gps_offset", "embedded_offset", "decision", "review_notes",
]
ROUTE_MODES = {"BICYCLE", "DRIVE", "TRANSIT"}
REVIEW_ACTIONS = {"approve_route", "approve_flight", "skip", "pending"}
DEFAULT_INCLUDE_FLIGHTS = True
DEFAULT_THRESHOLDS_PATH = Path("thresholds.json")


def load_thresholds(path=DEFAULT_THRESHOLDS_PATH):
    """Load the single source of truth for tunable reconstruction policy."""
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if value.get("version") != 1:
        raise ValueError(f"unsupported thresholds config version in {path}")
    required = {"gps_fix", "classification", "fallback", "walking", "flight_sampling", "budget", "footprint_landmark_regression"}
    missing = required - value.keys()
    if missing:
        raise ValueError(f"thresholds config is missing: {', '.join(sorted(missing))}")
    return value


def configure_thresholds(path=DEFAULT_THRESHOLDS_PATH):
    """Load threshold aliases used by pipeline stages and direct library callers."""
    global THRESHOLDS, TRANSIT_BICYCLE_FALLBACK_METERS
    global FALLBACK_MAX_DISTANCE_RATIO, FALLBACK_MAX_DURATION_RATIO
    global FLIGHT_CRUISE_KMH, FLIGHT_SAMPLE_SECONDS, FLIGHT_SPACING_METERS
    global FLIGHT_MIN_INTERVALS, FLIGHT_MAX_INTERVALS
    global GPS_FIX_FRESH_SECONDS, GPS_FIX_MAX_AUTO_RETIME_SECONDS, GPS_FIX_COLLAPSE_METERS
    global BUDGET_WARNING_FRACTION
    THRESHOLDS = load_thresholds(path)
    fallback = THRESHOLDS["fallback"]
    flight = THRESHOLDS["flight_sampling"]
    gps = THRESHOLDS["gps_fix"]
    TRANSIT_BICYCLE_FALLBACK_METERS = float(fallback["transit_to_bicycle_max_meters"])
    FALLBACK_MAX_DISTANCE_RATIO = float(fallback["max_route_to_straight_ratio"])
    FALLBACK_MAX_DURATION_RATIO = float(fallback["max_route_duration_to_photo_gap_ratio"])
    FLIGHT_CRUISE_KMH = float(flight["assumed_cruise_kmh"])
    FLIGHT_SAMPLE_SECONDS = int(flight["sample_seconds"])
    FLIGHT_SPACING_METERS = FLIGHT_CRUISE_KMH * 1000 / 3600 * FLIGHT_SAMPLE_SECONDS
    FLIGHT_MIN_INTERVALS = int(flight["min_intervals"])
    FLIGHT_MAX_INTERVALS = int(flight["max_intervals"])
    GPS_FIX_FRESH_SECONDS = int(gps["fresh_seconds"])
    GPS_FIX_MAX_AUTO_RETIME_SECONDS = int(gps["max_auto_retime_seconds"])
    GPS_FIX_COLLAPSE_METERS = float(gps["collapse_same_fix_meters"])
    BUDGET_WARNING_FRACTION = float(THRESHOLDS["budget"]["warning_fraction"])
    return THRESHOLDS


configure_thresholds()

# Constants used by the public EvilTransform/coordtransform GCJ-02 algorithm.
GCJ_AXIS = 6378245.0
GCJ_ECCENTRICITY_SQUARED = 0.00669342162296594323


def cli() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--backup", type=Path, default=DEFAULT_BACKUP)
    common.add_argument("--app-start", default=DEFAULT_CUTOFF)
    common.add_argument("--thresholds", type=Path, default=DEFAULT_THRESHOLDS_PATH)

    analyze = sub.add_parser("analyze", parents=[common], help="create API-free review checkpoint")
    analyze.add_argument("--photos", type=Path, nargs="+", default=[Path("photos")])
    analyze.add_argument("--manifest", type=Path, default=OUTPUTS / "review/interpolation_review.csv")
    analyze.add_argument("--report", type=Path, default=OUTPUTS / "review/interpolation_report.md")
    analyze.add_argument("--state", type=Path, default=OUTPUTS / "intermediate/reconstruction_state.json")
    analyze.add_argument("--timezone-review", type=Path, default=OUTPUTS / "review/timezone_review.csv")
    analyze.add_argument("--gps-fix-fresh-seconds", type=int)
    analyze.add_argument("--gps-fix-max-auto-retime-seconds", type=int)
    analyze.add_argument("--feedback", type=Path, default=OUTPUTS / "review/trajectory_feedback.json")
    analyze.add_argument(
        "--ground-only-review", action="store_true",
        help="force flight/ambiguous/anomalous candidates to skip so no unsafe air or fabricated ground path is approved",
    )

    fetch = sub.add_parser("fetch", help="fetch approved route geometry")
    fetch.add_argument("--manifest", type=Path, default=OUTPUTS / "review/interpolation_review.csv")
    fetch.add_argument("--state", type=Path, default=OUTPUTS / "intermediate/reconstruction_state.json")
    fetch.add_argument("--progress", type=Path, default=OUTPUTS / "intermediate/routes_progress.json")
    fetch.add_argument("--report", type=Path, default=OUTPUTS / "review/route_fetch_report.md")
    fetch.add_argument("--max-api-calls", type=int, required=True)
    fetch.add_argument("--acknowledge-80-percent", action="store_true")
    fetch.add_argument("--thresholds", type=Path, default=DEFAULT_THRESHOLDS_PATH)
    fetch.add_argument("--feedback", type=Path, default=OUTPUTS / "review/trajectory_feedback.json")
    fetch.add_argument("--reuse-manifest", type=Path, help="older reviewed manifest whose filename-pair cache entries may be reused")

    final = sub.add_parser("finalize", parents=[common], help="merge reviewed reconstruction")
    final.add_argument("--manifest", type=Path, default=OUTPUTS / "review/interpolation_review.csv")
    final.add_argument("--state", type=Path, default=OUTPUTS / "intermediate/reconstruction_state.json")
    final.add_argument("--progress", type=Path, default=OUTPUTS / "intermediate/routes_progress.json")
    final.add_argument("--osm-coordinate-audit", type=Path, default=OUTPUTS / "intermediate/osm_coordinate_comparison.json")
    final.add_argument("--output", type=Path, default=OUTPUTS / "final/backup-data_updated.csv")
    final.add_argument("--report", type=Path, default=OUTPUTS / "final/final_reconstruction_report.md")
    final.add_argument("--duplicate-seconds", type=int, default=60)
    final.add_argument("--duplicate-meters", type=float, default=100.0)
    final.add_argument(
        "--discard-backup-before-cutoff", action="store_true",
        help="drop every source-backup row before --app-start before adding reviewed photo/route reconstruction",
    )
    final.add_argument(
        "--allow-pending-as-skip", action="store_true",
        help="write a clearly reported checkpoint by omitting pending segments instead of treating it as review-complete",
    )
    final.add_argument(
        "--include-flights", action=argparse.BooleanOptionalAction,
        default=DEFAULT_INCLUDE_FLIGHTS,
        help="include approved pre-app flight interpolation (use --no-include-flights for ground-only output)",
    )

    refresh = sub.add_parser("refresh-report", help="regenerate report after editing review decisions")
    refresh.add_argument("--manifest", type=Path, default=OUTPUTS / "review/interpolation_review.csv")
    refresh.add_argument("--state", type=Path, default=OUTPUTS / "intermediate/reconstruction_state.json")
    refresh.add_argument("--report", type=Path, default=OUTPUTS / "review/interpolation_report.md")
    refresh.add_argument("--thresholds", type=Path, default=DEFAULT_THRESHOLDS_PATH)

    diagnose = sub.add_parser("diagnose-transit", help="retry named segments as TRANSIT and retain raw responses")
    diagnose.add_argument("segment_ids", nargs="+")
    diagnose.add_argument("--manifest", type=Path, default=OUTPUTS / "review/interpolation_review.csv")
    diagnose.add_argument("--progress", type=Path, default=OUTPUTS / "intermediate/routes_progress.json")
    diagnose.add_argument("--max-api-calls", type=int, required=True)
    diagnose.add_argument("--thresholds", type=Path, default=DEFAULT_THRESHOLDS_PATH)
    return parser.parse_args()


def atomic_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def load_feedback(path: Path) -> dict:
    """Load private, durable review lessons keyed by stable photo filenames."""
    if not path.exists():
        return {"version": 1, "global_notes": [], "day_context": [], "segment_overrides": [], "mode_blocks": [], "failure_policies": [], "review_outcomes": []}
    value = json.loads(path.read_text(encoding="utf-8"))
    if value.get("version") != 1:
        raise ValueError(f"unsupported feedback registry version in {path}")
    for name in ("global_notes", "day_context", "segment_overrides", "mode_blocks", "failure_policies", "review_outcomes"):
        value.setdefault(name, [])
        if not isinstance(value[name], list):
            raise ValueError(f"feedback field {name!r} must be a list")
    return value


def _stable_pair(row):
    return Path(row["origin_file"]).name, Path(row["destination_file"]).name


def feedback_rule_matches(rule, row):
    origin, destination = _stable_pair(row)
    return (
        origin == Path(rule["origin_file"]).name
        and destination == Path(rule["destination_file"]).name
        and (not rule.get("local_day") or rule["local_day"] == row["local_day"])
    )


def apply_feedback(rows, feedback):
    """Apply explicit user decisions after heuristics and copied manifest decisions."""
    applied = []
    for rule in feedback["segment_overrides"]:
        action = rule.get("action")
        mode = rule.get("proposed_mode", "")
        if action not in REVIEW_ACTIONS:
            raise ValueError(f"feedback rule {rule.get('id', '(unnamed)')}: invalid action")
        if action == "approve_route" and mode not in ROUTE_MODES:
            raise ValueError(f"feedback rule {rule.get('id', '(unnamed)')}: approved route needs a valid mode")
        matches = [row for row in rows if feedback_rule_matches(rule, row)]
        if len(matches) > 1:
            raise ValueError(f"feedback rule {rule.get('id', '(unnamed)')} matched multiple segments; add local_day")
        if not matches:
            continue
        row = matches[0]
        row["action"] = action
        row["proposed_mode"] = mode if action == "approve_route" else ""
        row["review_notes"] = rule.get("review_notes", row["review_notes"])
        applied.append(rule.get("id", f"{rule['origin_file']}→{rule['destination_file']}"))
    return applied


def record_review_outcomes(feedback, predicted_rows, reviewed_rows, eligible_pairs=None):
    """Persist classification-versus-review outcomes for confidence calibration."""
    existing = {
        (item["origin_file"], item["destination_file"], item["reviewed_action"], item.get("reviewed_mode", ""))
        for item in feedback["review_outcomes"]
    }
    added = 0
    for predicted, reviewed in zip(predicted_rows, reviewed_rows):
        pair_day = (*_stable_pair(reviewed), reviewed["local_day"])
        if eligible_pairs is not None and pair_day not in eligible_pairs:
            continue
        if reviewed["action"] == "pending":
            continue
        origin, destination = _stable_pair(reviewed)
        key = (origin, destination, reviewed["action"], reviewed.get("proposed_mode", ""))
        if key in existing:
            continue
        predicted_mode = predicted.get("proposed_mode", "")
        predicted_action = predicted["action"]
        expected_review_action = {
            "land_route": "approve_route",
            "flight": "approve_flight",
            "flight_or_intercity": "approve_flight",
            "possible_drive_with_dwell": "approve_route",
        }.get(predicted["classification"], predicted_action)
        feedback_override = (
            reviewed["action"] != expected_review_action
            or (
                expected_review_action == "approve_route"
                and reviewed.get("proposed_mode", "") != predicted_mode
            )
        )
        feedback["review_outcomes"].append({
            "origin_file": origin, "destination_file": destination,
            "local_day": reviewed["local_day"],
            "predicted_classification": predicted["classification"],
            "predicted_confidence": predicted["confidence"],
            "predicted_action": predicted_action, "predicted_mode": predicted_mode,
            "reviewed_action": reviewed["action"],
            "reviewed_mode": reviewed.get("proposed_mode", ""),
            "overrode_prediction": feedback_override,
        })
        existing.add(key)
        added += 1
    return added


def confidence_calibration(feedback):
    grouped = defaultdict(lambda: {"reviewed": 0, "overrides": 0})
    for outcome in feedback.get("review_outcomes", []):
        key = (outcome["predicted_classification"], outcome["predicted_confidence"])
        grouped[key]["reviewed"] += 1
        grouped[key]["overrides"] += bool(outcome.get("overrode_prediction"))
    return grouped


def failure_policy_for(row, mode, status, feedback):
    origin = row.get("origin_country", "")
    destination = row.get("destination_country", "")
    region = origin if origin == destination else f"{origin}→{destination}"
    for policy in feedback.get("failure_policies", []):
        if (
            policy.get("region") in (None, "", region)
            and policy.get("primary_mode") in (None, "", mode)
            and policy.get("failure_type") in (None, "", status)
        ):
            return policy
    return None


def grouped_failure_patterns(rows, progress, feedback=None):
    """Batch recurring route failures by country, mode, and failure type."""
    by_id = {row["segment_id"]: row for row in rows}
    feedback = feedback or {"failure_policies": []}
    groups = defaultdict(lambda: {"count": 0, "segments": [], "policy_ids": set()})
    for attempt in progress.get("attempt_log", []):
        if attempt.get("status") == "success":
            continue
        row = by_id.get(attempt.get("segment_id"), {})
        origin = row.get("origin_country", "??") or "??"
        destination = row.get("destination_country", "??") or "??"
        region = origin if origin == destination else f"{origin}→{destination}"
        key = (region, attempt.get("mode", "unknown"), attempt.get("status", "failure"))
        groups[key]["count"] += 1
        policy = failure_policy_for(row, attempt.get("mode", "unknown"), attempt.get("status", "failure"), feedback)
        if policy:
            groups[key]["policy_ids"].add(policy.get("id", "unnamed_policy"))
        if len(groups[key]["segments"]) < 5:
            groups[key]["segments"].append(attempt.get("segment_id", "unknown"))
    return groups


def reuse_cached_routes_by_photo_pair(rows, previous_rows, progress):
    """Re-key paid cache entries when GPS retiming changes unstable segment hashes."""
    previous_by_pair = {(*_stable_pair(row), row["local_day"]): row for row in previous_rows}
    previous_candidates = [
        row for row in previous_rows
        if row["segment_id"] in progress.get("routes", {})
    ]
    reused = []
    for row in rows:
        if row["segment_id"] in progress.get("routes", {}):
            continue
        old = previous_by_pair.get((*_stable_pair(row), row["local_day"]))
        cached = progress.get("routes", {}).get(old["segment_id"]) if old else None
        if not cached:
            endpoint_matches = []
            for candidate in previous_candidates:
                candidate_route = progress["routes"][candidate["segment_id"]]
                if candidate_route.get("reviewed_mode", candidate_route.get("mode")) != row.get("proposed_mode"):
                    continue
                origin_error = haversine(
                    float(row["origin_latitude"]), float(row["origin_longitude"]),
                    float(candidate["origin_latitude"]), float(candidate["origin_longitude"]),
                )
                destination_error = haversine(
                    float(row["destination_latitude"]), float(row["destination_longitude"]),
                    float(candidate["destination_latitude"]), float(candidate["destination_longitude"]),
                )
                if origin_error <= 20 and destination_error <= 20:
                    endpoint_matches.append(candidate)
            if len(endpoint_matches) == 1:
                old = endpoint_matches[0]
                cached = progress["routes"][old["segment_id"]]
        if not cached or cached.get("reviewed_mode", cached.get("mode")) != row.get("proposed_mode"):
            continue
        progress["routes"][row["segment_id"]] = cached
        reused.append({"old_segment_id": old["segment_id"], "new_segment_id": row["segment_id"]})
    if reused:
        progress.setdefault("cache_rekeys", []).extend(reused)
    return reused


def percentile(values, fraction: float) -> float:
    if not values:
        raise ValueError("cannot take percentile of an empty sample")
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] * (upper - position) + ordered[upper] * (position - lower)


def learn_model(rows: list[dict], cutoff: int) -> dict:
    new = sorted((row for row in rows if row["dataTime"] >= cutoff), key=lambda row: row["dataTime"])
    if len(new) < 100:
        raise ValueError("not enough post-app backup points to learn motion density")
    samples = []
    step_types = Counter()
    for first, second in zip(new, new[1:]):
        dt = second["dataTime"] - first["dataTime"]
        if not 0 < dt <= 600:
            continue
        distance = haversine(first["latitude"], first["longitude"], second["latitude"], second["longitude"])
        implied = distance / dt * 3.6
        recorded = second["speed"] * 3.6 if second["speed"] >= 0 else implied
        if not math.isfinite(implied) or implied > 500 or recorded > 500:
            continue
        samples.append({"dt": dt, "distance": distance, "speed": max(implied, recorded)})
        step_types[second["stepType"]] += 1
    if len(samples) < 100:
        raise ValueError("not enough clean post-app motion pairs")
    moving_speeds = [sample["speed"] for sample in samples if sample["speed"] >= 1.0]
    # Empirical tails refine, but never expand beyond the requested real-world bands.
    walk_max = min(7.0, max(5.0, percentile(moving_speeds, 0.35)))
    cycle_max = min(25.0, max(18.0, percentile(moving_speeds, 0.65)))
    # GPS outliers exist even in app data, so the empirical tail may refine but not
    # move the flight boundary outside the requested 150--200 km/h review band.
    flight_min = min(200.0, max(150.0, percentile(moving_speeds, 0.995)))
    regimes = {
        "walk": (1.0, walk_max),
        "bicycle": (walk_max, cycle_max),
        "drive": (cycle_max, flight_min),
        "fast": (flight_min, 500.0),
    }
    density = {}
    counts = {}
    defaults = {"walk": (35, 45), "bicycle": (12, 55), "drive": (7, 100), "fast": (20, 500)}
    for name, (low, high) in regimes.items():
        selected = [sample for sample in samples if low <= sample["speed"] < high and sample["distance"] > 2]
        counts[name] = len(selected)
        if len(selected) >= 20:
            density[name] = {
                "seconds": round(percentile([sample["dt"] for sample in selected], 0.5), 2),
                "meters": round(percentile([sample["distance"] for sample in selected], 0.5), 2),
            }
        else:
            density[name] = {"seconds": defaults[name][0], "meters": defaults[name][1]}
    # App flight-like samples contain GPS jumps with two-second timestamps. They
    # are evidence of noise, not a useful target of tens of thousands of points.
    density["fast"]["seconds"] = max(20.0, density["fast"]["seconds"])
    density["fast"]["meters"] = max(500.0, density["fast"]["meters"])
    return {
        "training_rows": len(new), "clean_pairs": len(samples),
        "thresholds_kmh": {"walk_max": round(walk_max, 3), "cycle_max": round(cycle_max, 3), "flight_min": round(flight_min, 3)},
        "density": density, "regime_counts": counts,
        "step_type_counts": {str(key): value for key, value in sorted(step_types.items())},
        "generated_step_type": max(step_types, key=step_types.get) if step_types else 0,
    }


@cache
def timezone_tools():
    try:
        from timezonefinder import TimezoneFinder
        import reverse_geocoder
        from global_land_mask import globe
    except ImportError as exc:
        raise RuntimeError("install dependencies first: python3 -m pip install -r requirements.txt") from exc
    return TimezoneFinder(in_memory=True), reverse_geocoder, globe


def load_timezone_decisions(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != TIMEZONE_REVIEW_FIELDS:
            raise ValueError("timezone review schema changed; restore all columns")
        rows = list(reader)
    for row in rows:
        if row["decision"] not in ("pending", "gps", "embedded", "skip"):
            raise ValueError(f'{row["file"]}: invalid timezone decision {row["decision"]!r}')
    return {row["file"]: row for row in rows}


def write_timezone_review(path: Path, conflicts: list[dict], previous: dict[str, dict]) -> None:
    previous_by_basename = {}
    duplicate_basenames = set()
    for previous_file, previous_row in previous.items():
        basename = Path(previous_file).name
        if basename in previous_by_basename:
            duplicate_basenames.add(basename)
        else:
            previous_by_basename[basename] = previous_row
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=TIMEZONE_REVIEW_FIELDS)
        writer.writeheader()
        for item in conflicts:
            basename = Path(item["file"]).name
            old = previous.get(item["file"], {})
            if not old and basename not in duplicate_basenames:
                old = previous_by_basename.get(basename, {})
            writer.writerow({
                "file": item["file"], "wall_time": item["date"],
                "latitude": f'{item["latitude"]:.7f}', "longitude": f'{item["longitude"]:.7f}',
                "gps_timezone": item["zone"], "gps_offset": item["gps_offset"],
                "embedded_offset": item["embedded_offset"],
                "decision": old.get("decision", "pending"),
                "review_notes": old.get("review_notes", ""),
            })


def parse_gps_fix_timestamp(row):
    """Return an EXIF GPS UTC timestamp, or None when its date/time is unavailable."""
    date_text = get_tag(row, "GPSDateStamp")
    time_text = get_tag(row, "GPSTimeStamp")
    if not date_text or not time_text:
        return None
    try:
        clock = time_text.split(".", 1)[0]
        parsed = datetime.strptime(f"{date_text} {clock}", "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None
    return int(parsed.replace(tzinfo=timezone.utc).timestamp())


def choose_location_timestamp(capture_timestamp, gps_fix_timestamp, fresh_seconds=GPS_FIX_FRESH_SECONDS,
                              max_auto_retime_seconds=GPS_FIX_MAX_AUTO_RETIME_SECONDS):
    """Choose the timestamp belonging to a coordinate and describe GPS freshness."""
    if gps_fix_timestamp is None:
        return capture_timestamp, "missing", None
    age = capture_timestamp - gps_fix_timestamp
    if age < -fresh_seconds:
        return capture_timestamp, "future_fix_invalid", age
    if age <= fresh_seconds:
        return capture_timestamp, "fresh", age
    if age <= max_auto_retime_seconds:
        return gps_fix_timestamp, "stale_retimed", age
    return None, "too_stale_review", age


def normalized_photos(directories, cutoff: int, timezone_review: Path,
                      gps_fix_fresh_seconds=GPS_FIX_FRESH_SECONDS,
                      gps_fix_max_auto_retime_seconds=GPS_FIX_MAX_AUTO_RETIME_SECONDS) -> tuple[list[dict], list[dict], Counter]:
    finder, reverse_geocoder, _ = timezone_tools()
    decisions = load_timezone_decisions(timezone_review)
    decisions_by_basename = {}
    ambiguous_decision_names = set()
    for decision_file, decision_row in decisions.items():
        basename = Path(decision_file).name
        if basename in decisions_by_basename:
            ambiguous_decision_names.add(basename)
        else:
            decisions_by_basename[basename] = decision_row
    if isinstance(directories, (str, Path)):
        directories = [Path(directories)]
    exif_rows = []
    for directory in directories:
        files = photo_files(directory)
        exif_rows.extend(extract_exif(directory, len(files)))
    anchors, conflicts, skipped = [], [], Counter()
    coords = []
    prepared = []
    for row in exif_rows:
        lat = finite_float(get_tag(row, "GPSLatitude")); lon = finite_float(get_tag(row, "GPSLongitude"))
        source = get_tag(row, "SourceFile") or "(unknown file)"
        if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            skipped["no or invalid GPS"] += 1; continue
        try:
            local_dt = parse_local_datetime(get_tag(row, "DateTimeOriginal"))
        except ValueError:
            skipped["missing or invalid timestamp"] += 1; continue
        zone_name = finder.timezone_at(lat=lat, lng=lon)
        if not zone_name:
            skipped["timezone lookup failed"] += 1; continue
        embedded = get_tag(row, "OffsetTimeOriginal")
        if not embedded:
            skipped["missing embedded offset"] += 1; continue
        zone = ZoneInfo(zone_name)
        aware = local_dt.replace(tzinfo=zone)
        chosen_timezone = zone_name
        actual_offset = aware.strftime("%z")
        actual_offset = actual_offset[:3] + ":" + actual_offset[3:]
        timezone_conflict = actual_offset != embedded
        if timezone_conflict:
            conflict = {"file": source, "date": str(local_dt), "zone": zone_name, "gps_offset": actual_offset, "embedded_offset": embedded, "latitude": lat, "longitude": lon}
            stable_decision = None if Path(source).name in ambiguous_decision_names else decisions_by_basename.get(Path(source).name)
            decision = (decisions.get(source) or stable_decision or {}).get("decision", "pending")
            conflict["decision"] = decision
            conflicts.append(conflict)
            if decision == "skip":
                skipped["timezone conflict explicitly skipped"] += 1
                continue
            if decision == "embedded":
                sign = 1 if embedded[0] == "+" else -1
                offset = sign * (int(embedded[1:3]) * 60 + int(embedded[4:6]))
                aware = local_dt.replace(tzinfo=timezone(timedelta(minutes=offset)))
                chosen_timezone = f"embedded:{embedded}"
                timezone_conflict = False
            elif decision == "gps":
                timezone_conflict = False
        capture_timestamp = int(aware.timestamp())
        gps_fix_timestamp = parse_gps_fix_timestamp(row)
        timestamp, gps_fix_status, gps_fix_age = choose_location_timestamp(
            capture_timestamp, gps_fix_timestamp, gps_fix_fresh_seconds,
            gps_fix_max_auto_retime_seconds,
        )
        if timestamp is None:
            skipped["GPS fix too stale for automatic use"] += 1
            continue
        if timestamp >= cutoff:
            skipped["at/after app start"] += 1; continue
        coords.append((lat, lon)); prepared.append((
            row, source, lat, lon, local_dt, chosen_timezone, timestamp,
            capture_timestamp, gps_fix_timestamp, gps_fix_status, gps_fix_age, aware.tzinfo,
            timezone_conflict,
        ))
    countries = reverse_geocoder.search(coords, mode=1) if coords else []
    for prepared_row, country in zip(prepared, countries):
        (row, source, lat, lon, local_dt, zone_name, timestamp, capture_timestamp,
         gps_fix_timestamp, gps_fix_status, gps_fix_age, location_tz, timezone_conflict) = prepared_row
        altitude = finite_float(get_tag(row, "GPSAltitude"), 0.0)
        if get_tag(row, "GPSAltitudeRef").lower() in ("1", "below sea level") and altitude > 0:
            altitude = -altitude
        anchors.append({
            "source": source, "dataTime": timestamp,
            "local_time": datetime.fromtimestamp(timestamp, location_tz).replace(tzinfo=None).isoformat(sep=" "),
            "captureTime": capture_timestamp, "capture_local_time": local_dt.isoformat(sep=" "),
            "gps_fix_time": gps_fix_timestamp, "gps_fix_age_seconds": gps_fix_age,
            "gps_fix_status": gps_fix_status,
            "timezone": zone_name, "timezone_conflict": timezone_conflict,
            "country": country.get("cc", ""), "locType": 1,
            "longitude": lon, "latitude": lat, "heading": finite_float(get_tag(row, "GPSImgDirection"), 0.0),
            "accuracy": 35.0, "speed": -1.0, "distance": 0.0,
            "isBackForeground": 1, "stepType": 0, "altitude": altitude,
        })
    anchors.sort(key=lambda item: (item["dataTime"], item["source"]))
    collapsed = []
    for anchor in anchors:
        same_stale_fix = (
            collapsed
            and anchor["gps_fix_status"] == "stale_retimed"
            and collapsed[-1]["gps_fix_status"] == "stale_retimed"
            and anchor["gps_fix_time"] == collapsed[-1]["gps_fix_time"]
            and haversine(anchor["latitude"], anchor["longitude"],
                          collapsed[-1]["latitude"], collapsed[-1]["longitude"]) < GPS_FIX_COLLAPSE_METERS
        )
        if same_stale_fix:
            # Keep the latest photo as the representative of a shared old fix.
            if anchor["captureTime"] >= collapsed[-1]["captureTime"]:
                collapsed[-1] = anchor
            skipped["shared stale GPS-fix burst anchors collapsed"] += 1
        else:
            collapsed.append(anchor)
    anchors = collapsed
    return anchors, conflicts, skipped


def slerp(lat1, lon1, lat2, lon2, fraction):
    p1, l1, p2, l2 = map(math.radians, (lat1, lon1, lat2, lon2))
    def vector(p, l): return (math.cos(p) * math.cos(l), math.cos(p) * math.sin(l), math.sin(p))
    a, b = vector(p1, l1), vector(p2, l2)
    dot = max(-1.0, min(1.0, sum(x * y for x, y in zip(a, b))))
    omega = math.acos(dot)
    if omega < 1e-12:
        return lat1, lon1
    scale = math.sin(omega)
    v = tuple((math.sin((1-fraction)*omega)*a[i] + math.sin(fraction*omega)*b[i]) / scale for i in range(3))
    return math.degrees(math.atan2(v[2], math.hypot(v[0], v[1]))), math.degrees(math.atan2(v[1], v[0]))


def in_mainland_china_bounds(lat, lon):
    """Return whether a point is inside the standard GCJ-02 transform bounds."""
    return 0.8293 <= lat <= 55.8271 and 72.004 <= lon <= 137.8347


def _gcj_transform_lat(x, y):
    value = -100 + 2*x + 3*y + .2*y*y + .1*x*y + .2*math.sqrt(abs(x))
    value += (20*math.sin(6*x*math.pi) + 20*math.sin(2*x*math.pi)) * 2/3
    value += (20*math.sin(y*math.pi) + 40*math.sin(y/3*math.pi)) * 2/3
    return value + (160*math.sin(y/12*math.pi) + 320*math.sin(y*math.pi/30)) * 2/3


def _gcj_transform_lon(x, y):
    value = 300 + x + 2*y + .1*x*x + .1*x*y + .1*math.sqrt(abs(x))
    value += (20*math.sin(6*x*math.pi) + 20*math.sin(2*x*math.pi)) * 2/3
    value += (20*math.sin(x*math.pi) + 40*math.sin(x/3*math.pi)) * 2/3
    return value + (150*math.sin(x/12*math.pi) + 300*math.sin(x/30*math.pi)) * 2/3


def wgs84_to_gcj02(lat, lon):
    """Convert WGS84 to GCJ-02 using the established offline transform."""
    if not in_mainland_china_bounds(lat, lon):
        return lat, lon
    dlat = _gcj_transform_lat(lon - 105, lat - 35)
    dlon = _gcj_transform_lon(lon - 105, lat - 35)
    radians = math.radians(lat)
    magic = 1 - GCJ_ECCENTRICITY_SQUARED * math.sin(radians) ** 2
    root = math.sqrt(magic)
    dlat = dlat * 180 / ((GCJ_AXIS * (1 - GCJ_ECCENTRICITY_SQUARED)) / (magic * root) * math.pi)
    dlon = dlon * 180 / (GCJ_AXIS / root * math.cos(radians) * math.pi)
    return lat + dlat, lon + dlon


def gcj02_to_wgs84_exact(lat, lon):
    """Invert GCJ-02 to WGS84 to sub-meter tolerance without an external API."""
    if not in_mainland_china_bounds(lat, lon):
        return lat, lon
    min_lat, max_lat = lat - .01, lat + .01
    min_lon, max_lon = lon - .01, lon + .01
    candidate = (lat, lon)
    for _ in range(30):
        candidate = ((min_lat + max_lat) / 2, (min_lon + max_lon) / 2)
        projected = wgs84_to_gcj02(*candidate)
        delta_lat, delta_lon = projected[0] - lat, projected[1] - lon
        if max(abs(delta_lat), abs(delta_lon)) < 1e-7:
            break
        if delta_lat > 0:
            max_lat = candidate[0]
        else:
            min_lat = candidate[0]
        if delta_lon > 0:
            max_lon = candidate[1]
        else:
            min_lon = candidate[1]
    return candidate


def should_apply_gcj_inverse(audit):
    """Require strong dataset-level endpoint evidence before shifting CN routes."""
    if not audit:
        return False
    raw = [value for item in audit for value in item["raw_endpoint_m"]]
    converted = [value for item in audit for value in item["hypothetical_endpoint_m"]]
    return (
        statistics.median(converted) + 50 < statistics.median(raw)
        and statistics.median(converted) < statistics.median(raw) * .6
    )


def gcj_route_interior_to_wgs84(geometry):
    """Convert route-network vertices while retaining pass-through WGS84 endpoints."""
    if len(geometry) < 3:
        return list(geometry)
    return [geometry[0], *[gcj02_to_wgs84_exact(*point) for point in geometry[1:-1]], geometry[-1]]


def ocean_fraction(first, second, samples=21):
    _, _, globe = timezone_tools()
    ocean = 0
    for index in range(1, samples - 1):
        lat, lon = slerp(first["latitude"], first["longitude"], second["latitude"], second["longitude"], index / (samples - 1))
        if not bool(globe.is_land(lat, lon)):
            ocean += 1
    return ocean / (samples - 2)


def segment_id(first, second) -> str:
    raw = f'{first["source"]}|{first["dataTime"]}|{second["source"]}|{second["dataTime"]}'
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def classify(first, second, model):
    gap = second["dataTime"] - first["dataTime"]
    distance = haversine(first["latitude"], first["longitude"], second["latitude"], second["longitude"])
    speed = distance / gap * 3.6 if gap > 0 else math.inf
    thresholds = model["thresholds_kmh"]
    policy = THRESHOLDS["classification"]
    short_distance = float(policy["short_distance_meters"])
    ocean_sample_min = float(policy["ocean_sample_min_distance_meters"])
    very_long = float(policy["very_long_distance_meters"])
    ocean = ocean_fraction(first, second) if distance >= ocean_sample_min else 0.0
    countries_differ = bool(first["country"] and second["country"] and first["country"] != second["country"])
    mode = ""; confidence = "high"
    if gap <= 0 and distance < short_distance:
        category, action, reason = "duplicate_timestamp", "skip", "same/non-increasing timestamp without material displacement"
    elif gap <= 0 or (gap < float(policy["anomaly_max_gap_seconds"]) and distance >= short_distance):
        category, action, reason, confidence = "anomaly", "pending", "non-positive/under-one-minute gap with large displacement", "low"
    elif distance < short_distance:
        category, action, reason = "short", "skip", "distance below 1 km"
    elif (
        distance >= float(policy["possible_drive_with_dwell_min_meters"])
        and gap <= float(policy["possible_drive_with_dwell_max_seconds"])
        and speed >= float(policy["possible_drive_with_dwell_min_speed_kmh"])
        and speed < thresholds["walk_max"]
    ):
        category, action, reason, mode, confidence = (
            "possible_drive_with_dwell", "pending",
            "walking-like endpoint average over 2+ km may hide parking/sightseeing dwell",
            "DRIVE", "low",
        )
    elif speed < thresholds["walk_max"]:
        category, action, reason = "walking_or_idle", "skip", "implied speed below learned walking ceiling"
    elif gap > float(policy["long_idle_seconds"]) and speed < thresholds["cycle_max"]:
        category, action, reason = "long_idle", "skip", "gap exceeds 6 hours without anomalously high speed"
    elif speed >= thresholds["flight_min"] and distance >= float(policy["flight_min_distance_meters"]):
        category, action, reason = "flight", "pending", "speed exceeds learned flight threshold over 100 km"
    elif distance >= very_long and speed >= float(policy["very_long_min_speed_kmh"]) and (countries_differ or ocean >= float(policy["international_ocean_fraction"])):
        category, action, reason = "flight", "pending", "very long international/ocean-crossing displacement at flight-like speed"
    elif ocean >= float(policy["ocean_flight_fraction"]) and distance >= ocean_sample_min:
        category, action, reason = "flight", "pending", "great-circle path is substantially over ocean"
    elif countries_differ and distance >= very_long:
        category, action, reason, confidence = "flight_or_intercity", "pending", "different countries and very long distance", "medium"
    elif speed < thresholds["cycle_max"]:
        category, action, reason, mode = "land_route", "pending", "cycling/local-transit speed band", "BICYCLE"
    elif speed < thresholds["flight_min"]:
        category, action, reason, mode = "land_route", "pending", "driving/intercity speed band", "DRIVE"
        if distance >= float(policy["intercity_ambiguity_meters"]):
            confidence, reason = "medium", reason + "; DRIVE/TRANSIT ambiguous"
    else:
        category, action, reason, confidence = "ambiguous", "pending", "does not satisfy a safe automatic rule", "low"
    return gap, distance, speed, ocean, category, action, reason, mode, confidence


def manifest_rows(anchors, model):
    rows = []
    for first, second in zip(anchors, anchors[1:]):
        if first.get("timezone_conflict") or second.get("timezone_conflict"):
            gap = second["dataTime"] - first["dataTime"]
            distance = haversine(first["latitude"], first["longitude"], second["latitude"], second["longitude"])
            speed = distance / gap * 3.6 if gap > 0 else math.inf
            ocean, category, action, reason, mode, confidence = 0.0, "timezone_conflict", "pending", "dependent anchor has unresolved GPS/EXIF timezone disagreement", "", "low"
        else:
            gap, distance, speed, ocean, category, action, reason, mode, confidence = classify(first, second, model)
        rows.append({
            "segment_id": segment_id(first, second), "local_day": first["local_time"][:10],
            "origin_file": first["source"], "destination_file": second["source"],
            "origin_time_utc": datetime.fromtimestamp(first["dataTime"], timezone.utc).isoformat(),
            "destination_time_utc": datetime.fromtimestamp(second["dataTime"], timezone.utc).isoformat(),
            "origin_local_time": first["local_time"], "destination_local_time": second["local_time"],
            "origin_timezone": first["timezone"], "destination_timezone": second["timezone"],
            "origin_latitude": f'{first["latitude"]:.7f}', "origin_longitude": f'{first["longitude"]:.7f}',
            "destination_latitude": f'{second["latitude"]:.7f}', "destination_longitude": f'{second["longitude"]:.7f}',
            "gap_seconds": gap, "distance_meters": f"{distance:.2f}", "implied_speed_kmh": f"{speed:.3f}",
            "ocean_fraction": f"{ocean:.3f}", "origin_country": first["country"], "destination_country": second["country"],
            "classification": category, "confidence": confidence, "reason": reason,
            "proposed_mode": mode, "action": action, "review_notes": "",
        })
    return rows


def write_manifest(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=MANIFEST_FIELDS)
        writer.writeheader(); writer.writerows(rows)


def read_manifest(path):
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != MANIFEST_FIELDS:
            raise ValueError("review manifest schema changed; rerun analyze or restore all columns")
        rows = list(reader)
    for row in rows:
        if row["action"] not in REVIEW_ACTIONS:
            raise ValueError(f'{row["segment_id"]}: invalid action {row["action"]!r}')
        if row["action"] == "approve_route" and row["proposed_mode"] not in ROUTE_MODES:
            raise ValueError(f'{row["segment_id"]}: approved route needs BICYCLE, DRIVE, or TRANSIT')
    return rows


def analysis_report(path, rows, model, anchors, conflicts, skipped, cutoff, feedback=None, applied_feedback=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    counts = Counter(row["classification"] for row in rows)
    action_counts = Counter(row["action"] for row in rows)
    proposed = sum(bool(row["proposed_mode"]) for row in rows)
    lines = [
        "# Pre-app interpolation review", "", "**Checkpoint: no Routes API calls have been made.**", "",
        f"- Cutoff: `{datetime.fromtimestamp(cutoff, timezone.utc).isoformat()}` (`2026-05-29 00:00:00 +08:00`)",
        f"- Pre-cutoff photo anchors: {len(anchors)}", f"- Photo-to-photo gaps: {len(rows)}",
        f"- Proposed paid route calls if every candidate is approved: {proposed}",
        f"- Timezone conflicts requiring correction: {len(conflicts)}", "",
        "## Learned app behavior", "",
        f"- Training rows: {model['training_rows']}; clean pairs: {model['clean_pairs']}",
        f"- Thresholds (km/h): `{json.dumps(model['thresholds_kmh'], sort_keys=True)}`",
        f"- Density: `{json.dumps(model['density'], sort_keys=True)}`",
        f"- stepType counts: `{json.dumps(model['step_type_counts'], sort_keys=True)}`; generated value: `{model['generated_step_type']}`", "",
        "## Review instructions", "",
        "- Change every `pending` action in `interpolation_review.csv` to `approve_route`, `approve_flight`, or `skip`.",
        "- Resolve every `pending` row in `timezone_review.csv` as `gps`, `embedded`, or `skip`, then rerun analyze before reviewing gaps.",
        "- For `approve_route`, confirm or change `proposed_mode` to `BICYCLE`, `DRIVE`, or `TRANSIT`.",
        "- Fetch refuses to run while any row remains pending.",
        "- Fetch requires `--max-api-calls`, pauses at 80%, saves progress after every success, and hard-stops at the limit.", "",
        "## Review status", "",
    ]
    lines.extend(f"- {name}: {count}" for name, count in sorted(action_counts.items()))
    lines += ["",
        "## Classification totals", "",
    ]
    lines.extend(f"- {name}: {count}" for name, count in sorted(counts.items()))
    if feedback is not None:
        lines += ["", "## Learned review feedback", ""]
        lines.append(f"- Durable filename-based overrides applied: {len(applied_feedback or [])}")
        for rule_id in applied_feedback or []:
            lines.append(f"  - `{rule_id}`")
        calibration = confidence_calibration(feedback)
        lines += ["", "### Confidence calibration", "", "| Predicted class | Confidence | Reviewed | Overrides | Override rate |", "|---|---|---:|---:|---:|"]
        for (classification, confidence), values in sorted(calibration.items()):
            rate = values["overrides"] / values["reviewed"] if values["reviewed"] else 0
            lines.append(f"| {classification} | {confidence} | {values['reviewed']} | {values['overrides']} | {rate:.1%} |")
    if skipped:
        lines += ["", "## Photo exclusions", ""] + [f"- {name}: {count}" for name, count in sorted(skipped.items())]
    if conflicts:
        lines += ["", "## Timezone conflicts", "", "| File | Wall time | GPS timezone | GPS offset | Embedded offset |", "|---|---|---|---|---|"]
        for item in conflicts:
            lines.append(f"| {item['file']} | {item['date']} | {item['zone']} | {item['gps_offset']} | {item['embedded_offset']} |")
    lines += ["", "## Day-by-day gaps", ""]
    grouped = defaultdict(list)
    for row in rows: grouped[row["local_day"]].append(row)
    for day in sorted(grouped):
        lines += [f"### {day}", "", "| Segment | Gap | Distance | Speed | Decision | Mode | Reason |", "|---|---:|---:|---:|---|---|---|"]
        for row in grouped[day]:
            lines.append(f"| {row['segment_id']} | {int(row['gap_seconds'])/60:.1f} min | {float(row['distance_meters'])/1000:.2f} km | {float(row['implied_speed_kmh']):.1f} km/h | {row['action']} / {row['classification']} | {row['proposed_mode'] or '—'} | {row['reason']} |")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def analyze(args):
    fresh_seconds = args.gps_fix_fresh_seconds if args.gps_fix_fresh_seconds is not None else GPS_FIX_FRESH_SECONDS
    max_retime_seconds = args.gps_fix_max_auto_retime_seconds if args.gps_fix_max_auto_retime_seconds is not None else GPS_FIX_MAX_AUTO_RETIME_SECONDS
    if fresh_seconds < 0 or max_retime_seconds < fresh_seconds:
        raise ValueError("GPS-fix thresholds must satisfy 0 <= fresh <= max auto-retime")
    cutoff = parse_app_start(args.app_start)
    backup = load_backup(args.backup)
    model = learn_model(backup, cutoff)
    previous_timezone_decisions = load_timezone_decisions(args.timezone_review)
    anchors, conflicts, skipped = normalized_photos(
        args.photos, cutoff, args.timezone_review, fresh_seconds, max_retime_seconds,
    )
    write_timezone_review(args.timezone_review, conflicts, previous_timezone_decisions)
    unresolved_conflicts = [item for item in conflicts if item["decision"] == "pending"]
    feedback = load_feedback(getattr(args, "feedback", OUTPUTS / "review/trajectory_feedback.json"))
    prior = {}
    if args.manifest.exists():
        prior = {row["segment_id"]: row for row in read_manifest(args.manifest)}
    prior_by_pair = {(*_stable_pair(row), row["local_day"]): row for row in prior.values()}
    rows = manifest_rows(anchors, model)
    predicted_rows = [dict(row) for row in rows]
    predicted_by_pair = {(*_stable_pair(row), row["local_day"]): row for row in predicted_rows}
    eligible_pairs = set()
    for row in rows:
        old = prior.get(row["segment_id"]) or prior_by_pair.get((*_stable_pair(row), row["local_day"]))
        if old and old["action"] != "pending":
            row["action"] = old["action"]
            row["proposed_mode"] = old["proposed_mode"]
            row["review_notes"] = old["review_notes"]
            predicted = predicted_by_pair[(*_stable_pair(row), row["local_day"])]
            if (
                old["action"] != predicted["action"]
                or bool(old["review_notes"])
            ):
                eligible_pairs.add((*_stable_pair(row), row["local_day"]))
    applied_feedback = apply_feedback(rows, feedback)
    for rule in feedback["segment_overrides"]:
        for row in rows:
            if feedback_rule_matches(rule, row):
                eligible_pairs.add((*_stable_pair(row), row["local_day"]))
    if getattr(args, "ground_only_review", False):
        for row in rows:
            if row["action"] == "approve_flight" or row["classification"] in {"flight", "flight_or_intercity", "ambiguous", "anomaly"}:
                row["action"] = "skip"
                row["proposed_mode"] = ""
                row["review_notes"] = "Ground-only policy: no flight interpolation and no fabricated route for unsafe/ambiguous movement."
    record_review_outcomes(feedback, predicted_rows, rows, eligible_pairs)
    atomic_json(args.feedback, feedback)
    write_manifest(args.manifest, rows)
    atomic_json(args.state, {"version": 2, "cutoff": cutoff, "backup": str(args.backup), "model": model, "anchors": anchors, "timezone_conflicts": unresolved_conflicts, "photo_exclusions": dict(skipped), "thresholds": THRESHOLDS, "feedback_applied": applied_feedback})
    analysis_report(args.report, rows, model, anchors, unresolved_conflicts, skipped, cutoff, feedback, applied_feedback)
    print(f"Analysis only: {len(anchors)} anchors, {len(rows)} gaps, {sum(bool(r['proposed_mode']) for r in rows)} possible paid calls.")
    print(f"Review {args.manifest} and {args.report}; no API calls were made.")


def decode_polyline(encoded, minimum_points=2):
    coordinates=[]; index=lat=lon=0
    while index < len(encoded):
        values=[]
        for _ in range(2):
            result=shift=0
            while True:
                if index >= len(encoded): raise ValueError("truncated encoded polyline")
                value=ord(encoded[index])-63; index+=1; result |= (value & 0x1f) << shift; shift += 5
                if value < 0x20: break
            values.append(~(result >> 1) if result & 1 else result >> 1)
        lat += values[0]; lon += values[1]; coordinates.append([lat / 1e5, lon / 1e5])
    if len(coordinates) < minimum_points:
        raise ValueError(f"route polyline has fewer than {minimum_points} points")
    return coordinates


class NoRouteError(ValueError):
    """A valid Routes API response that contains no route geometry."""

    def __init__(self, message, request_body=None, response_body=None):
        super().__init__(message)
        self.request_body = request_body
        self.response_body = response_body


class RouteDecodeError(ValueError):
    """A Routes response contained geometry that could not be decoded completely."""

    def __init__(self, message, request_body, response_body, encoded_length):
        super().__init__(message)
        self.request_body = request_body
        self.response_body = response_body
        self.encoded_length = encoded_length


def route_request_body(row, mode, now=None):
    body = {
        "origin": {"location": {"latLng": {"latitude": float(row["origin_latitude"]), "longitude": float(row["origin_longitude"])}}},
        "destination": {"location": {"latLng": {"latitude": float(row["destination_latitude"]), "longitude": float(row["destination_longitude"])}}},
        "travelMode": mode, "computeAlternativeRoutes": False,
        "polylineQuality": "HIGH_QUALITY", "polylineEncoding": "ENCODED_POLYLINE",
        "languageCode": "en-US", "units": "METRIC",
    }
    if mode == "DRIVE":
        body["routingPreference"] = "TRAFFIC_UNAWARE"
    elif mode == "TRANSIT":
        departure = (now or datetime.now(timezone.utc)) + timedelta(minutes=15)
        body["departureTime"] = departure.isoformat(timespec="seconds").replace("+00:00", "Z")
        body["transitPreferences"] = {
            "allowedTravelModes": ["BUS", "SUBWAY", "TRAIN", "LIGHT_RAIL", "RAIL"],
            "routingPreference": "LESS_WALKING",
        }
    return body


def route_duration_seconds(value):
    text = str(value or "")
    if not text.endswith("s"):
        raise ValueError(f"unsupported Routes duration {value!r}")
    return float(text[:-1])


def bicycle_fallback_plausibility(row, route):
    """Return ratios and acceptance for a TRANSIT→BICYCLE fallback."""
    straight = float(row["distance_meters"])
    photo_gap = float(row["gap_seconds"])
    route_distance = float(route["distance_meters"])
    route_duration = route_duration_seconds(route["duration"])
    distance_ratio = route_distance / straight if straight > 0 else math.inf
    duration_ratio = route_duration / photo_gap if photo_gap > 0 else math.inf
    return {
        "route_distance_meters": route_distance,
        "route_duration_seconds": route_duration,
        "straight_distance_meters": straight,
        "photo_gap_seconds": photo_gap,
        "distance_ratio": distance_ratio,
        "duration_ratio": duration_ratio,
        "implausible": (
            distance_ratio > FALLBACK_MAX_DISTANCE_RATIO
            or duration_ratio > FALLBACK_MAX_DURATION_RATIO
        ),
    }


def sync_implausible_fallbacks(rows, progress):
    """Mark cached implausible fallbacks without deleting already-billed geometry."""
    markers = progress.setdefault("skipped_implausible_fallback", {})
    changed = False
    for row in rows:
        sid = row["segment_id"]
        route = progress.get("routes", {}).get(sid)
        is_fallback = bool(
            route and row["action"] == "approve_route"
            and row["proposed_mode"] == "TRANSIT" and route.get("mode") == "BICYCLE"
        )
        if not is_fallback:
            continue
        metrics = bicycle_fallback_plausibility(row, route)
        if metrics["implausible"] and markers.get(sid) != metrics:
            markers[sid] = metrics
            changed = True
        elif not metrics["implausible"] and sid in markers:
            del markers[sid]
            changed = True
    return changed


def request_route(row, api_key, mode=None):
    mode = mode or row["proposed_mode"]
    body = route_request_body(row, mode)
    field_mask = "routes.duration,routes.distanceMeters,routes.polyline.encodedPolyline"
    if mode == "TRANSIT":
        field_mask += ",routes.legs.steps.travelMode,routes.legs.steps.transitDetails"
    request = urllib.request.Request(
        "https://routes.googleapis.com/directions/v2:computeRoutes",
        data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type":"application/json", "X-Goog-Api-Key":api_key, "X-Goog-FieldMask":field_mask},
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            payload=json.load(response)
    except urllib.error.HTTPError as exc:
        detail=exc.read(1000).decode("utf-8", "replace")
        raise RuntimeError(f"Routes API HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError(f"Routes API network failure: {exc}") from exc
    routes=payload.get("routes") or []
    if not routes: raise NoRouteError("Routes API returned no valid route", body, payload)
    route=routes[0]
    encoded = route.get("polyline", {}).get("encodedPolyline")
    if not isinstance(encoded, str):
        raise RouteDecodeError("route response has no encoded polyline string", body, payload, 0)
    try:
        geometry = decode_polyline(encoded)
    except (TypeError, ValueError) as exc:
        raise RouteDecodeError(f"route polyline decode failed: {exc}", body, payload, len(encoded)) from exc
    return {"mode":mode, "distance_meters":route.get("distanceMeters"), "duration":route.get("duration"), "geometry":geometry, "request_body":body, "raw_response":payload}


def write_fetch_report(path, approved, progress, calls, limit, status, remaining):
    path.parent.mkdir(parents=True, exist_ok=True)
    total = progress.get("api_calls_total", calls)
    lines = ["# Routes fetch checkpoint", "", f"- Status: **{status}**", f"- Calls made this invocation: {calls}", f"- Cumulative API calls attempted: {total} / {limit}", f"- Approved route segments: {len(approved)}", f"- Successfully cached routes: {sum(1 for row in approved if row['segment_id'] in progress.get('routes', {}))}", f"- Short transit segments skipped after BICYCLE fallback also returned no route: {len(progress.get('skipped_no_route', {}))}", f"- Implausible TRANSIT→BICYCLE fallbacks retained in cache but excluded from finalization: {len(progress.get('skipped_implausible_fallback', {}))}", f"- Approved routes still unprocessed: {remaining}", "", "Progress and the cumulative call counter are resumable; cached successful calls will not be repeated."]
    feedback = {"failure_policies": progress.get("feedback_failure_policies", [])}
    groups = grouped_failure_patterns(approved, progress, feedback)
    if groups:
        lines += ["", "## Batched recurring failures", "", "Routine failures are grouped for one review instead of being surfaced segment-by-segment.", "", "| Region | Mode | Failure | Count | Applied feedback policy | Example segments |", "|---|---|---|---:|---|---|"]
        for (region, mode, failure), values in sorted(groups.items()):
            policies = ", ".join(sorted(values["policy_ids"])) or "default"
            lines.append(f"| {region} | {mode} | {failure} | {values['count']} | {policies} | {', '.join(values['segments'])} |")
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def fetch(args):
    if args.max_api_calls <= 0: raise ValueError("--max-api-calls must be positive")
    state=json.loads(args.state.read_text(encoding="utf-8"))
    if state.get("timezone_conflicts"):
        raise ValueError("timezone conflicts remain; resolve timezone_review.csv and rerun analyze before fetch")
    rows=read_manifest(args.manifest)
    feedback = load_feedback(getattr(args, "feedback", OUTPUTS / "review/trajectory_feedback.json"))
    unresolved=[row for row in rows if row["action"] == "pending"]
    if unresolved: raise ValueError(f"{len(unresolved)} manifest rows remain pending; resolve them before fetch")
    api_key=os.environ.get("GOOGLE_ROUTES_API_KEY")
    if not api_key: raise RuntimeError("GOOGLE_ROUTES_API_KEY is not set; no API calls were made")
    approved=[row for row in rows if row["action"] == "approve_route"]
    progress=json.loads(args.progress.read_text(encoding="utf-8")) if args.progress.exists() else {"version":1,"routes":{},"api_calls_total":0,"warning_acknowledged":False}
    progress.setdefault("api_calls_total", 0)
    progress.setdefault("warning_acknowledged", False)
    progress.setdefault("pending_fallback", {})
    progress.setdefault("skipped_no_route", {})
    progress.setdefault("attempt_log", [])
    progress.setdefault("decode_failures", [])
    progress["feedback_failure_policies"] = feedback.get("failure_policies", [])
    if getattr(args, "reuse_manifest", None):
        reused = reuse_cached_routes_by_photo_pair(rows, read_manifest(args.reuse_manifest), progress)
        if reused:
            atomic_json(args.progress, progress)
            print(f"Reused {len(reused)} cached routes by stable photo pair; no API calls made for them.")
    if sync_implausible_fallbacks(rows, progress):
        atomic_json(args.progress, progress)
    if args.acknowledge_80_percent:
        progress["warning_acknowledged"] = True
        atomic_json(args.progress, progress)
    threshold=max(1, math.ceil(args.max_api_calls * BUDGET_WARNING_FRACTION)); calls=0

    def is_cached(row):
        cached = progress["routes"].get(row["segment_id"])
        return bool(cached and cached.get("reviewed_mode", cached.get("mode")) == row["proposed_mode"])

    def remaining_count():
        return sum(
            not is_cached(item) and item["segment_id"] not in progress["skipped_no_route"]
            for item in approved
        )

    def budget_checkpoint():
        remaining = remaining_count()
        if progress["api_calls_total"] >= args.max_api_calls:
            atomic_json(args.progress, progress); write_fetch_report(args.report, approved, progress, calls, args.max_api_calls, "hard call limit reached", remaining)
            print(f"STOP: cumulative hard limit {args.max_api_calls} reached; {remaining} routes remain. Progress saved to {args.progress}.")
            return 76
        if progress["api_calls_total"] >= threshold and not progress["warning_acknowledged"]:
            atomic_json(args.progress, progress); write_fetch_report(args.report, approved, progress, calls, args.max_api_calls, "paused at 80% checkpoint", remaining)
            print(f"PAUSED: {progress['api_calls_total']}/{args.max_api_calls} cumulative calls reached the 80% checkpoint; {remaining} routes remain.")
            print("Review the fetch report, then rerun with --acknowledge-80-percent to continue.")
            return 75
        return None

    def call_once(row, mode):
        nonlocal calls
        calls += 1
        progress["api_calls_total"] += 1
        atomic_json(args.progress, progress)
        return request_route(row, api_key, mode)

    def log_decode_failure(row, mode, error):
        progress["decode_failures"].append({
            "segment_id": row["segment_id"], "mode": mode,
            "error": str(error), "encoded_length": error.encoded_length,
            "request_body": error.request_body, "raw_response": error.response_body,
        })
        atomic_json(args.progress, progress)

    for row in approved:
        cached = progress["routes"].get(row["segment_id"])
        if is_cached(row) or row["segment_id"] in progress["skipped_no_route"]:
            continue
        if cached:
            del progress["routes"][row["segment_id"]]
        mode = progress["pending_fallback"].get(row["segment_id"], row["proposed_mode"])
        stop = budget_checkpoint()
        if stop is not None:
            return stop
        try:
            route = call_once(row, mode)
        except NoRouteError as exc:
            progress["attempt_log"].append({
                "segment_id": row["segment_id"], "mode": mode, "status": "no_route",
                "request_body": exc.request_body, "raw_response": exc.response_body,
            })
            atomic_json(args.progress, progress)
            policy = failure_policy_for(row, mode, "no_route", feedback)
            if policy and policy.get("decision") == "skip_and_batch_report":
                progress["skipped_no_route"][row["segment_id"]] = {
                    "primary_mode": mode, "fallback_mode": "", "distance_meters": float(row["distance_meters"]),
                    "feedback_policy": policy.get("id", "unnamed_policy"),
                }
                atomic_json(args.progress, progress)
                continue
            if policy and policy.get("decision") == "pause_for_review":
                write_fetch_report(args.report, approved, progress, calls, args.max_api_calls, "paused by recurring-failure feedback policy", remaining_count())
                raise
            if progress["pending_fallback"].get(row["segment_id"]) == mode:
                progress["pending_fallback"].pop(row["segment_id"], None)
                progress["skipped_no_route"][row["segment_id"]] = {
                    "primary_mode": row["proposed_mode"], "fallback_mode": mode,
                    "distance_meters": float(row["distance_meters"]),
                }
                atomic_json(args.progress, progress)
                continue
            if mode == row["proposed_mode"] and mode == "TRANSIT" and float(row["distance_meters"]) <= TRANSIT_BICYCLE_FALLBACK_METERS:
                progress["pending_fallback"][row["segment_id"]] = "BICYCLE"
                atomic_json(args.progress, progress)
                stop = budget_checkpoint()
                if stop is not None:
                    return stop
                try:
                    route = call_once(row, "BICYCLE")
                except NoRouteError as fallback_exc:
                    progress["attempt_log"].append({
                        "segment_id": row["segment_id"], "mode": "BICYCLE", "status": "no_route",
                        "request_body": fallback_exc.request_body, "raw_response": fallback_exc.response_body,
                    })
                    progress["pending_fallback"].pop(row["segment_id"], None)
                    progress["skipped_no_route"][row["segment_id"]] = {
                        "primary_mode": "TRANSIT", "fallback_mode": "BICYCLE",
                        "distance_meters": float(row["distance_meters"]),
                    }
                    atomic_json(args.progress, progress)
                    continue
                except RouteDecodeError as decode_exc:
                    log_decode_failure(row, "BICYCLE", decode_exc)
                    write_fetch_report(args.report, approved, progress, calls, args.max_api_calls, "aborted on fallback polyline decode failure", remaining_count())
                    raise
                except Exception:
                    atomic_json(args.progress, progress)
                    write_fetch_report(args.report, approved, progress, calls, args.max_api_calls, "aborted on unexpected fallback failure", remaining_count())
                    raise
            else:
                atomic_json(args.progress, progress)
                write_fetch_report(args.report, approved, progress, calls, args.max_api_calls, "aborted on non-routine no-route response", remaining_count())
                raise
        except RouteDecodeError as decode_exc:
            log_decode_failure(row, mode, decode_exc)
            write_fetch_report(args.report, approved, progress, calls, args.max_api_calls, "aborted on polyline decode failure", remaining_count())
            raise
        except Exception:
            atomic_json(args.progress, progress)
            write_fetch_report(args.report, approved, progress, calls, args.max_api_calls, "aborted on unexpected API failure", remaining_count())
            raise
        route["reviewed_mode"] = row["proposed_mode"]
        progress["routes"][row["segment_id"]] = route
        sync_implausible_fallbacks([row], progress)
        progress["pending_fallback"].pop(row["segment_id"], None)
        atomic_json(args.progress, progress)
    write_fetch_report(args.report, approved, progress, calls, args.max_api_calls, "complete", 0)
    print(f"Fetched all approved routes; {calls} API calls this invocation.")
    return 0


def bearing(lat1, lon1, lat2, lon2):
    p1,p2=map(math.radians,(lat1,lat2)); dl=math.radians(lon2-lon1)
    return (math.degrees(math.atan2(math.sin(dl)*math.cos(p2), math.cos(p1)*math.sin(p2)-math.sin(p1)*math.cos(p2)*math.cos(dl)))+360)%360


def path_length(path): return sum(haversine(*a, *b) for a,b in zip(path,path[1:]))


def point_along(path, fraction):
    lengths=[haversine(*a,*b) for a,b in zip(path,path[1:])]; target=sum(lengths)*fraction; traversed=0
    for index,length in enumerate(lengths):
        if traversed+length >= target and length:
            f=(target-traversed)/length; a,b=path[index],path[index+1]
            return a[0]+(b[0]-a[0])*f, a[1]+(b[1]-a[1])*f
        traversed += length
    return path[-1]


def generated_points(first, second, geometry, density, step_type):
    total=path_length(geometry); gap=second["dataTime"]-first["dataTime"]
    count=max(math.ceil(gap/density["seconds"]), math.ceil(total/density["meters"]))
    count=min(count, 20_000, max(1, gap))
    locations=[point_along(geometry,index/count) for index in range(count+1)]
    result=[]
    for index in range(1,count):
        fraction=index/count; lat,lon=locations[index]; prior=locations[index-1]; following=locations[index+1]
        timestamp=round(first["dataTime"]+gap*fraction); dt=max(1,timestamp-round(first["dataTime"]+gap*(index-1)/count))
        distance=haversine(*prior,lat,lon)
        result.append({"dataTime":timestamp,"locType":1,"longitude":lon,"latitude":lat,"heading":bearing(lat,lon,*following),"accuracy":35.0,"speed":distance/dt,"distance":distance,"isBackForeground":1,"stepType":step_type,"altitude":first["altitude"]+(second["altitude"]-first["altitude"])*fraction})
    return result


def flight_interval_count(first, second):
    distance = haversine(first["latitude"], first["longitude"], second["latitude"], second["longitude"])
    return min(FLIGHT_MAX_INTERVALS, max(FLIGHT_MIN_INTERVALS, math.ceil(distance / FLIGHT_SPACING_METERS)))


def generated_flight_points(first, second, step_type):
    """Sample a true great-circle directly at cruise-speed-derived density."""
    count = flight_interval_count(first, second)
    gap = second["dataTime"] - first["dataTime"]
    locations = [
        slerp(first["latitude"], first["longitude"], second["latitude"], second["longitude"], index/count)
        for index in range(count + 1)
    ]
    result = []
    for index in range(1, count):
        fraction = index / count
        lat, lon = locations[index]
        timestamp = round(first["dataTime"] + gap * fraction)
        prior, following = locations[index - 1], locations[index + 1]
        prior_timestamp = round(first["dataTime"] + gap * (index - 1) / count)
        distance = haversine(*prior, lat, lon)
        result.append({
            "dataTime": timestamp, "locType": 1, "longitude": lon, "latitude": lat,
            "heading": bearing(lat, lon, *following), "accuracy": 35.0,
            "speed": distance / max(1, timestamp - prior_timestamp),
            "distance": distance, "isBackForeground": 1, "stepType": step_type,
            "altitude": first["altitude"] + (second["altitude"] - first["altitude"]) * fraction,
        })
    return result


def finalize(args):
    rows=read_manifest(args.manifest)
    pending_rows = [row for row in rows if row["action"] == "pending"]
    if pending_rows and not getattr(args, "allow_pending_as_skip", False):
        raise ValueError("manifest still has pending rows")
    state=json.loads(args.state.read_text(encoding="utf-8"))
    cutoff = state.get("cutoff")
    if cutoff is None:
        cutoff = parse_app_start(getattr(args, "app_start", DEFAULT_CUTOFF))
    if state.get("timezone_conflicts"): raise ValueError("timezone conflicts remain; rerun analyze after resolving timezone_review.csv")
    progress=json.loads(args.progress.read_text(encoding="utf-8")) if args.progress.exists() else {"routes":{}}
    if sync_implausible_fallbacks(rows, progress):
        atomic_json(args.progress, progress)
    anchors=state["anchors"]; by_id={segment_id(a,b):(a,b) for a,b in zip(anchors,anchors[1:])}
    china_datum_audit=[]
    for row in rows:
        if row["action"] != "approve_route" or row["origin_country"] != "CN" or row["destination_country"] != "CN":
            continue
        cached = progress.get("routes", {}).get(row["segment_id"])
        if not cached:
            continue
        first, second = by_id[row["segment_id"]]
        geometry = cached["geometry"]
        hypothetical = [gcj02_to_wgs84_exact(*point) for point in (geometry[0], geometry[-1])]
        china_datum_audit.append({
            "segment_id": row["segment_id"], "local_day": row["local_day"],
            "points": len(geometry),
            "verification_case": (
                float(row["origin_longitude"]) < 121.7
                and float(row["destination_longitude"]) > 121.75
                and 31.0 < float(row["destination_latitude"]) < 31.4
            ),
            "raw_endpoint_m": (
                haversine(first["latitude"], first["longitude"], *geometry[0]),
                haversine(*geometry[-1], second["latitude"], second["longitude"]),
            ),
            "hypothetical_endpoint_m": (
                haversine(first["latitude"], first["longitude"], *hypothetical[0]),
                haversine(*hypothetical[1], second["latitude"], second["longitude"]),
            ),
        })
    raw_china_residuals = [value for item in china_datum_audit for value in item["raw_endpoint_m"]]
    converted_china_residuals = [value for item in china_datum_audit for value in item["hypothetical_endpoint_m"]]
    osm_coordinate_audit = {}
    osm_coordinate_audit_path = getattr(
        args, "osm_coordinate_audit", OUTPUTS / "intermediate/osm_coordinate_comparison.json"
    )
    if osm_coordinate_audit_path.exists():
        osm_coordinate_audit = json.loads(osm_coordinate_audit_path.read_text(encoding="utf-8"))
    apply_gcj_inverse = (
        osm_coordinate_audit.get("decision") == "interior_geometry_is_gcj02_shifted"
        and osm_coordinate_audit.get("segment_id") in {item["segment_id"] for item in china_datum_audit}
    )
    generated=[]; segment_counts=Counter(); flight_audit=[]; excluded_flight_audit=[]
    skipped_flights = [row for row in rows if row["classification"] == "flight" and row["action"] == "skip"]
    for row in rows:
        if row["action"] not in ("approve_route","approve_flight"): continue
        first,second=by_id[row["segment_id"]]
        if row["action"] == "approve_flight" and not getattr(args, "include_flights", DEFAULT_INCLUDE_FLIGHTS):
            excluded_flight_audit.append({
                "segment_id": row["segment_id"], "local_day": row["local_day"],
                "would_generate": len(generated_flight_points(first, second, state["model"]["generated_step_type"])),
            })
            segment_counts["excluded_flight_segments"] += 1
            continue
        if row["action"]=="approve_route":
            if row["segment_id"] in progress.get("skipped_implausible_fallback", {}):
                segment_counts["skipped_implausible_fallback"] += 1
                continue
            if row["segment_id"] in progress.get("skipped_no_route",{}):
                segment_counts["skipped_no_route"] += 1
                continue
            if row["segment_id"] not in progress.get("routes",{}): raise ValueError(f'{row["segment_id"]}: approved route has not been fetched')
            cached = progress["routes"][row["segment_id"]]
            if cached.get("reviewed_mode", cached.get("mode")) != row["proposed_mode"]: raise ValueError(f'{row["segment_id"]}: cached route does not match reviewed segment mode')
            geometry=cached["geometry"]
            if apply_gcj_inverse and row["origin_country"] == row["destination_country"] == "CN":
                geometry = gcj_route_interior_to_wgs84(geometry)
            regime="bicycle" if cached.get("mode")=="BICYCLE" else "drive"
            points=generated_points(first,second,geometry,state["model"]["density"][regime],state["model"]["generated_step_type"])
        else:
            points=generated_flight_points(first,second,state["model"]["generated_step_type"])
            distance = haversine(first["latitude"],first["longitude"],second["latitude"],second["longitude"])
            legacy_density = state["model"]["density"]["fast"]
            legacy_intervals = max(
                math.ceil((second["dataTime"] - first["dataTime"]) / legacy_density["seconds"]),
                math.ceil(distance / legacy_density["meters"]),
            )
            legacy_intervals = min(legacy_intervals, 20_000, max(1, second["dataTime"] - first["dataTime"]))
            flight_audit.append({
                "segment_id": row["segment_id"], "local_day": row["local_day"],
                "distance_m": distance, "legacy_points": max(0, legacy_intervals - 1),
                "generated_points": len(points),
            })
        generated.extend(points); segment_counts[row["action"]]+=len(points)
    backup=load_backup(args.backup)
    backup_source_rows = len(backup)
    discarded_backup_rows = 0
    if getattr(args, "discard_backup_before_cutoff", False):
        backup = [row for row in backup if row["dataTime"] >= cutoff]
        discarded_backup_rows = backup_source_rows - len(backup)
    photo_rows=[{key:value for key,value in anchor.items() if key in FIELDS} for anchor in anchors]
    additions, duplicate_count=remove_backup_duplicates(photo_rows+generated,backup,args.duplicate_seconds,args.duplicate_meters)
    merged=backup+additions; recompute_distances(merged)
    args.output.parent.mkdir(parents=True,exist_ok=True)
    fd,temp=tempfile.mkstemp(prefix=args.output.name+".",suffix=".tmp",dir=args.output.parent); os.close(fd)
    try:
        write_output(Path(temp),merged)
        with open(temp,encoding="utf-8",newline="") as handle:
            reader=csv.DictReader(handle); check=list(reader)
            if reader.fieldnames!=FIELDS or len(check)!=len(merged): raise ValueError("final CSV validation failed")
        os.replace(temp,args.output)
    except BaseException:
        try: os.unlink(temp)
        except FileNotFoundError: pass
        raise
    old_rows = sum(row["dataTime"] < cutoff for row in merged)
    new_rows = len(merged) - old_rows
    cutoff_iso = datetime.fromtimestamp(cutoff, timezone.utc).isoformat()
    report_lines = [
        "# Final reconstruction report", "",
        f"- Old/new cutoff: `{cutoff_iso}` (`2026-05-29 00:00:00 +08:00`)",
        f"- Old rows (before cutoff): {old_rows}",
        f"- New rows (at/after cutoff): {new_rows}",
        f"- Source backup rows: {backup_source_rows}",
        f"- Source backup rows discarded before cutoff: {discarded_backup_rows}",
        f"- Post-cutoff backup rows retained: {len(backup)}",
        f"- Photo anchors considered: {len(photo_rows)}",
        f"- Generated route points: {segment_counts['approve_route']}",
        f"- Generated flight/great-circle points: {segment_counts['approve_flight']}",
        f"- Flight interpolation toggle: {'included' if getattr(args, 'include_flights', DEFAULT_INCLUDE_FLIGHTS) else 'excluded (ground-transport-only display)'}",
        f"- Approved flight segments excluded by toggle: {segment_counts['excluded_flight_segments']}",
        f"- Pending segments omitted from this checkpoint: {len(pending_rows)}",
        f"- Short transit segments skipped after both TRANSIT and BICYCLE returned no route: {segment_counts['skipped_no_route']}",
        f"- Implausible TRANSIT→BICYCLE fallbacks skipped: {segment_counts['skipped_implausible_fallback']}",
        f"- Additions skipped as backup duplicates: {duplicate_count}",
        f"- Final rows: {len(merged)}", "",
        "Old/new is classified from `dataTime`; no extra column is added because Footprint requires the exact 11-column schema.",
        "All rows are sorted and have full-sequence distances recomputed.", "",
        "## Flight density and great-circle audit", "",
        f"- Cruise-speed assumption: {FLIGHT_CRUISE_KMH:.0f} km/h.",
        f"- Sampling interval: {FLIGHT_SAMPLE_SECONDS // 60} minutes of cruise, or {FLIGHT_SPACING_METERS / 1000:.1f} km.",
        f"- Interval bounds: {FLIGHT_MIN_INTERVALS}–{FLIGHT_MAX_INTERVALS} per flight (therefore {FLIGHT_MIN_INTERVALS - 1}–{FLIGHT_MAX_INTERVALS - 1} generated intermediate points).",
        "- Geometry: direct spherical SLERP on unit vectors. No linear latitude/longitude interpolation is used for generated flight points.", "",
    ]
    if excluded_flight_audit:
        report_lines.append("Approved flight interpolation omitted by `--no-include-flights` (photo anchors retained):")
        for item in excluded_flight_audit:
            report_lines.append(
                f"- `{item['segment_id']}` ({item['local_day']}): {item['would_generate']} great-circle points omitted."
            )
        report_lines.append("")
    for item in flight_audit:
        report_lines.append(
            f"- `{item['segment_id']}` ({item['local_day']}, {item['distance_m'] / 1000:.1f} km): "
            f"{item['legacy_points']} legacy-density points → {item['generated_points']} cruise-density great-circle points."
        )
    implausible_fallbacks = progress.get("skipped_implausible_fallback", {})
    report_lines.extend(["", "## Implausible BICYCLE fallback outcomes", ""])
    if implausible_fallbacks:
        current_rows_by_id = {item["segment_id"]: item for item in rows}
        reported_implausible = 0
        for sid, metrics in implausible_fallbacks.items():
            row = current_rows_by_id.get(sid)
            if row is None:
                continue
            reported_implausible += 1
            reasons = []
            if metrics["distance_ratio"] > FALLBACK_MAX_DISTANCE_RATIO:
                reasons.append(f"distance {metrics['distance_ratio']:.2f}×")
            if metrics["duration_ratio"] > FALLBACK_MAX_DURATION_RATIO:
                reasons.append(f"duration {metrics['duration_ratio']:.2f}×")
            report_lines.append(
                f"- `{sid}` ({row['local_day']}): skipped with no interpolation; "
                f"{', '.join(reasons)} the photo-endpoint baseline. Cached geometry retained for audit only."
            )
        if not reported_implausible:
            report_lines.append("- None in the current manifest (older cache audit markers were ignored).")
    else:
        report_lines.append("- None.")
    if skipped_flights:
        report_lines.extend(["", "Flight-classified segments still excluded by manual review (0 generated points):"])
        for item in skipped_flights:
            report_lines.append(
                f"- `{item['segment_id']}` ({item['local_day']}, {item['origin_country']}→{item['destination_country']}): "
                f"{item['review_notes']}"
            )
    report_lines.extend(["", "## Mainland China coordinate-system audit", ""])
    if china_datum_audit:
        report_lines.extend([
            f"- Audited CN→CN cached routes: {len(china_datum_audit)}.",
            f"- Median endpoint residual as returned: {statistics.median(raw_china_residuals):.1f} m.",
            f"- Median endpoint residual after hypothetical GCJ-02→WGS84 conversion: {statistics.median(converted_china_residuals):.1f} m.",
            (
                "- Decision: OSM WGS84 road comparison confirms that the cached interior route network is GCJ-02 shifted; "
                "GCJ-02→WGS84 conversion was applied to interior vertices of all listed CN→CN segments. "
                "The first/last route vertices and all photo anchors remain unchanged WGS84."
                if apply_gcj_inverse else
                "- Decision: no qualifying OSM interior-geometry audit was available; GCJ-02 conversion was not applied."
            ),
            f"- Segments converted: {', '.join('`{}`'.format(item['segment_id']) for item in china_datum_audit) if apply_gcj_inverse else 'none'}.", "",
        ])
        if osm_coordinate_audit:
            report_lines.append(
                f"- OSM verification `{osm_coordinate_audit.get('segment_id')}`: raw median nearest-road distance "
                f"{osm_coordinate_audit.get('raw_median_m', float('nan')):.1f} m versus "
                f"{osm_coordinate_audit.get('corrected_median_m', float('nan')):.1f} m after GCJ-02→WGS84; "
                f"sample wins raw {osm_coordinate_audit.get('raw_wins', 0)}, converted {osm_coordinate_audit.get('corrected_wins', 0)}."
            )
            report_lines.append(
                "- Viewer note: Amap and mainland-China Apple Maps tiles use GCJ-02. Plotting a true WGS84 CSV "
                "without viewer-side datum conversion can still look shifted even when the stored data is correct."
            )
        for item in china_datum_audit:
            report_lines.append(
                f"- `{item['segment_id']}` ({item['local_day']}, {item['points']} cached vertices"
                f"{', **Shanghai downtown → PVG verification case**' if item['verification_case'] else ''}): "
                f"raw endpoint residuals {item['raw_endpoint_m'][0]:.1f}/{item['raw_endpoint_m'][1]:.1f} m; "
                f"hypothetical converted residuals {item['hypothetical_endpoint_m'][0]:.1f}/{item['hypothetical_endpoint_m'][1]:.1f} m."
            )
    else:
        report_lines.append("- No CN→CN approved route segments were present; no conversion was considered.")
    report_lines.extend(["", "No Routes API calls were made during this offline regeneration.", ""])
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text("\n".join(report_lines), encoding="utf-8")
    print(f"Wrote validated final output: {args.output} ({len(merged)} rows)")


def refresh_report(args):
    state = json.loads(args.state.read_text(encoding="utf-8"))
    rows = read_manifest(args.manifest)
    analysis_report(
        args.report, rows, state["model"], state["anchors"],
        state.get("timezone_conflicts", []), Counter(state.get("photo_exclusions", {})),
        state["cutoff"],
    )
    print(f"Refreshed review report: {args.report}")


def diagnose_transit(args):
    if args.max_api_calls <= 0: raise ValueError("--max-api-calls must be positive")
    api_key = os.environ.get("GOOGLE_ROUTES_API_KEY")
    if not api_key: raise RuntimeError("GOOGLE_ROUTES_API_KEY is not set; no API calls were made")
    rows = {row["segment_id"]: row for row in read_manifest(args.manifest)}
    missing = [segment for segment in args.segment_ids if segment not in rows]
    if missing: raise ValueError(f"unknown segment ids: {', '.join(missing)}")
    progress = json.loads(args.progress.read_text(encoding="utf-8"))
    progress.setdefault("diagnostics", {})
    for segment in args.segment_ids:
        if progress.get("api_calls_total", 0) >= args.max_api_calls:
            atomic_json(args.progress, progress)
            raise RuntimeError(f"cumulative API call limit {args.max_api_calls} reached during diagnostics")
        progress["api_calls_total"] += 1
        atomic_json(args.progress, progress)
        try:
            result = request_route(rows[segment], api_key, "TRANSIT")
            progress["diagnostics"][segment] = {
                "status": "route_found", "request_body": result["request_body"],
                "raw_response": result["raw_response"], "route_result": result,
            }
        except NoRouteError as exc:
            progress["diagnostics"][segment] = {
                "status": "no_route", "request_body": exc.request_body,
                "raw_response": exc.response_body,
            }
        except Exception:
            atomic_json(args.progress, progress)
            raise
        atomic_json(args.progress, progress)
    for segment in args.segment_ids:
        print(segment, progress["diagnostics"][segment]["status"])
    print(f"Cumulative API calls: {progress['api_calls_total']} / {args.max_api_calls}")


def main():
    args=cli()
    try:
        configure_thresholds(args.thresholds)
        if args.command=="analyze": analyze(args); return 0
        if args.command=="fetch": return fetch(args)
        if args.command=="refresh-report": refresh_report(args); return 0
        if args.command=="diagnose-transit": diagnose_transit(args); return 0
        finalize(args); return 0
    except (OSError, RuntimeError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"error: {exc}",file=sys.stderr); return 1


if __name__ == "__main__": raise SystemExit(main())
