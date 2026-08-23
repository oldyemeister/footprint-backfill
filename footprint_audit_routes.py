#!/usr/bin/env python3
"""Offline integrity audit for cached route geometry and finalized trajectory points."""

from __future__ import annotations

import argparse
import bisect
import csv
import json
import math
import statistics
from datetime import datetime
from pathlib import Path

from footprint_convert import haversine, load_backup
from footprint_reconstruct import (
    decode_polyline,
    gcj_route_interior_to_wgs84,
    generated_points,
    path_length,
    read_manifest,
    segment_id,
)


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--country", default="JP")
    parser.add_argument("--manifest", type=Path, default=Path("outputs/runs/2026-08-22-three-year-ground-only/interpolation_review.csv"))
    parser.add_argument("--state", type=Path, default=Path("outputs/runs/2026-08-22-three-year-ground-only/reconstruction_state.json"))
    parser.add_argument("--progress", type=Path, default=Path("outputs/runs/2026-08-22-three-year-ground-only/routes_progress.json"))
    parser.add_argument("--osm-coordinate-audit", type=Path, default=Path("outputs/runs/2026-08-22-three-year-ground-only/osm_coordinate_comparison.json"))
    parser.add_argument("--backup", type=Path, default=Path("outputs/final/current/backUpData-all.csv"))
    parser.add_argument("--final", type=Path, default=Path("outputs/final/backup-data_updated.csv"))
    parser.add_argument("--report", type=Path, default=Path("outputs/work/footprint-route-integrity-report.md"))
    parser.add_argument("--duplicate-seconds", type=int, default=60)
    parser.add_argument("--duplicate-meters", type=float, default=100)
    return parser.parse_args()


def max_gap(points):
    if len(points) < 2:
        return 0.0
    return max(haversine(*first, *second) for first, second in zip(points, points[1:]))


def duplicate_positions(points, backup, seconds, meters):
    ordered = sorted(backup, key=lambda row: row["dataTime"])
    times = [row["dataTime"] for row in ordered]
    removed = []
    for index, point in enumerate(points):
        left = bisect.bisect_left(times, point["dataTime"] - seconds)
        right = bisect.bisect_right(times, point["dataTime"] + seconds)
        if any(
            haversine(point["latitude"], point["longitude"], row["latitude"], row["longitude"]) <= meters
            for row in ordered[left:right]
        ):
            removed.append(index)
    return removed


def raw_encoded_polyline(cached):
    try:
        return cached["raw_response"]["routes"][0]["polyline"]["encodedPolyline"]
    except (KeyError, IndexError, TypeError):
        return None


def same_geometry(first, second):
    return len(first) == len(second) and all(
        abs(a[0] - b[0]) < 1e-12 and abs(a[1] - b[1]) < 1e-12
        for a, b in zip(first, second)
    )


def duration_seconds(value):
    text = str(value or "0s")
    return float(text[:-1]) if text.endswith("s") else 0.0


def main():
    args = arguments()
    rows = read_manifest(args.manifest)
    state = json.loads(args.state.read_text(encoding="utf-8"))
    progress = json.loads(args.progress.read_text(encoding="utf-8"))
    osm_coordinate_audit = (
        json.loads(args.osm_coordinate_audit.read_text(encoding="utf-8"))
        if args.osm_coordinate_audit.exists() else {}
    )
    convert_cn_interiors = osm_coordinate_audit.get("decision") == "interior_geometry_is_gcj02_shifted"
    backup = load_backup(args.backup)
    final = load_backup(args.final)
    final_times = [row["dataTime"] for row in final]
    anchors = state["anchors"]
    by_id = {segment_id(first, second): (first, second) for first, second in zip(anchors, anchors[1:])}
    attempts = progress.get("attempt_log", [])
    selected = [
        row for row in rows
        if row["action"] == "approve_route"
        and args.country in (row["origin_country"], row["destination_country"])
        and row["segment_id"] in progress.get("routes", {})
    ]
    audits = []
    for row in selected:
        sid = row["segment_id"]
        cached = progress["routes"][sid]
        first, second = by_id[sid]
        geometry = cached["geometry"]
        finalization_geometry = (
            gcj_route_interior_to_wgs84(geometry)
            if convert_cn_interiors and row["origin_country"] == row["destination_country"] == "CN"
            else geometry
        )
        encoded = raw_encoded_polyline(cached)
        decode_status = "raw encoded polyline missing"
        if encoded is not None:
            try:
                decoded = decode_polyline(encoded)
                decode_status = "complete/exact cache match" if same_geometry(decoded, geometry) else "decoded geometry differs from cache"
            except Exception as exc:  # report the exact validation failure without accepting partial data
                decode_status = f"ERROR: {type(exc).__name__}: {exc}"

        regime = "bicycle" if cached.get("mode") == "BICYCLE" else "drive"
        density = state["model"]["density"][regime]
        generated = generated_points(first, second, finalization_geometry, density, state["model"]["generated_step_type"])
        generated_locations = [(first["latitude"], first["longitude"])]
        generated_locations += [(point["latitude"], point["longitude"]) for point in generated]
        generated_locations += [(second["latitude"], second["longitude"])]
        removed = duplicate_positions(generated, backup, args.duplicate_seconds, args.duplicate_meters)
        middle_removed = [index for index in removed if generated and .10 < (index + 1) / (len(generated) + 1) < .90]

        left = bisect.bisect_left(final_times, first["dataTime"])
        right = bisect.bisect_right(final_times, second["dataTime"])
        final_window = final[left:right]
        final_locations = [(point["latitude"], point["longitude"]) for point in final_window]
        transit_attempts = [
            attempt for attempt in attempts
            if attempt.get("segment_id") == sid and attempt.get("mode") == "TRANSIT"
        ]
        fallback = row["proposed_mode"] == "TRANSIT" and cached.get("mode") == "BICYCLE"
        fallback_skip = progress.get("skipped_implausible_fallback", {}).get(sid)
        fallback_integrity = "not a fallback"
        if fallback:
            failed_transit_has_geometry = any(
                bool((attempt.get("raw_response") or {}).get("routes")) for attempt in transit_attempts
            )
            if failed_transit_has_geometry:
                fallback_integrity = "WARNING: failed TRANSIT attempt unexpectedly contains route geometry"
            elif transit_attempts:
                fallback_integrity = f"clean BICYCLE cache; {len(transit_attempts)} logged TRANSIT no-route attempt(s) contain no geometry"
            else:
                fallback_integrity = "single BICYCLE cache only; historical TRANSIT attempt log unavailable; no mixed geometry is stored"

        geometry_max = max_gap(geometry)
        generated_max = max_gap(generated_locations)
        final_max = max_gap(final_locations)
        route_distance = float(cached.get("distance_meters") or 0)
        decoded_distance = path_length(geometry)
        straight_distance = float(row["distance_meters"])
        route_duration = duration_seconds(cached.get("duration"))
        photo_gap = float(row["gap_seconds"])
        distance_ratio = route_distance / straight_distance if straight_distance else math.inf
        duration_ratio = route_duration / photo_gap if photo_gap else math.inf
        endpoint_residuals = (
            haversine(first["latitude"], first["longitude"], *geometry[0]),
            haversine(*geometry[-1], second["latitude"], second["longitude"]),
        )
        issues = []
        if decode_status.startswith("ERROR") or decode_status == "decoded geometry differs from cache":
            issues.append("polyline validation")
        if geometry_max > 500:
            issues.append("cached geometry gap")
        if generated_max > max(500, density["meters"] * 4):
            issues.append("resampling gap")
        if middle_removed:
            issues.append("mid-route backup dedup")
        if fallback and "WARNING" in fallback_integrity:
            issues.append("fallback mixing")
        if fallback and (distance_ratio > 2 or duration_ratio > 2):
            issues.append("fallback route incompatible with photo gap")
        if final_max > max(1000, generated_max * 4):
            issues.append("final-output discontinuity")
        if max(endpoint_residuals) > 1000:
            issues.append("cached route does not reach photo endpoint")
        if route_distance and abs(decoded_distance - route_distance) / route_distance > .05:
            issues.append("polyline/API distance mismatch")
        audits.append({
            "row": row, "cached": cached, "decode": decode_status,
            "vertices": len(geometry), "geometry_max": geometry_max,
            "decoded_distance": decoded_distance, "api_distance": route_distance,
            "distance_ratio": distance_ratio, "duration_ratio": duration_ratio,
            "route_duration": route_duration, "photo_gap": photo_gap,
            "endpoint_residuals": endpoint_residuals,
            "generated": len(generated), "generated_max": generated_max,
            "removed": len(removed), "middle_removed": len(middle_removed),
            "final_rows": len(final_window), "final_max": final_max,
            "fallback": fallback, "fallback_integrity": fallback_integrity,
            "fallback_skip": fallback_skip,
            "issues": issues,
        })

    start_time = min(int(datetime.fromisoformat(row["origin_time_utc"]).timestamp()) for row in selected)
    end_time = max(int(datetime.fromisoformat(row["destination_time_utc"]).timestamp()) for row in selected)
    country_rows = [row for row in rows if args.country in (row["origin_country"], row["destination_country"])]
    spans = [
        (
            int(datetime.fromisoformat(row["origin_time_utc"]).timestamp()),
            int(datetime.fromisoformat(row["destination_time_utc"]).timestamp()),
            row,
        )
        for row in country_rows
    ]
    window = [point for point in final if start_time <= point["dataTime"] <= end_time]
    timeline_jumps = []
    for first, second in zip(window, window[1:]):
        distance = haversine(first["latitude"], first["longitude"], second["latitude"], second["longitude"])
        if distance < 500:
            continue
        owner = next(
            (row for start, end, row in spans if start <= first["dataTime"] and second["dataTime"] <= end),
            None,
        )
        timeline_jumps.append({"distance": distance, "seconds": second["dataTime"] - first["dataTime"], "owner": owner})
    owned_jump_groups = {}
    for jump in timeline_jumps:
        owner = jump["owner"]
        key = owner["segment_id"] if owner else "between/unowned"
        group = owned_jump_groups.setdefault(key, {"owner": owner, "count": 0, "max_distance": 0.0})
        group["count"] += 1
        group["max_distance"] = max(group["max_distance"], jump["distance"])

    lines = [
        f"# {args.country} route integrity audit", "",
        "Offline diagnostic only; no route geometry was patched and no API calls were made.", "",
        f"- Finalization datum handling: {'verified GCJ-02→WGS84 conversion for CN→CN interior vertices' if convert_cn_interiors else 'no coordinate conversion'}",
        f"- Segments audited: {len(audits)}",
        f"- Exact successful raw-polyline re-decodes: {sum(item['decode'] == 'complete/exact cache match' for item in audits)}",
        f"- Historical caches without retained raw encoded polyline: {sum(item['decode'] == 'raw encoded polyline missing' for item in audits)}",
        f"- Actual decode errors or cache mismatches: {sum(item['decode'].startswith('ERROR') or item['decode'] == 'decoded geometry differs from cache' for item in audits)}",
        f"- TRANSIT→BICYCLE fallbacks: {sum(item['fallback'] for item in audits)}",
        f"- Fallbacks with mixed TRANSIT geometry: {sum('WARNING' in item['fallback_integrity'] for item in audits if item['fallback'])}",
        f"- Segments with points in the middle 80% removed by backup dedup: {sum(bool(item['middle_removed']) for item in audits)}",
        f"- Segments flagged by at least one integrity check: {sum(bool(item['issues']) for item in audits)}", "",
        "## Segment results", "",
    ]
    for item in audits:
        row = item["row"]
        lines += [
            f"### `{row['segment_id']}` — {row['local_day']}", "",
            f"- Reviewed/cached mode: {row['proposed_mode']} / {item['cached'].get('mode')}",
            f"- Decode: {item['decode']} ({item['vertices']} vertices)",
            f"- Cached geometry: {item['decoded_distance']/1000:.2f} km; API distance: {item['api_distance']/1000:.2f} km; largest vertex gap: {item['geometry_max']:.1f} m",
            f"- Endpoint residuals: {item['endpoint_residuals'][0]:.1f}/{item['endpoint_residuals'][1]:.1f} m",
            f"- Plausibility: route/straight distance {item['distance_ratio']:.2f}×; API duration/photo gap {item['duration_ratio']:.2f}×",
            f"- Resampling: {item['generated']} intermediate points; largest sampled gap including anchors: {item['generated_max']:.1f} m",
            f"- Backup dedup: {item['removed']} generated points matched; {item['middle_removed']} were in the middle 80% of the route",
            f"- Final time window: {item['final_rows']} rows; largest consecutive spatial gap: {item['final_max']:.1f} m",
            f"- Fallback integrity: {item['fallback_integrity']}",
            f"- Finalization outcome: {'skipped as implausible fallback' if item['fallback_skip'] else 'included'}",
            f"- Flags: {', '.join(item['issues']) if item['issues'] else 'none'}", "",
        ]
    flagged = [item for item in audits if item["issues"]]
    lines += ["## Flagged-segment summary", ""]
    if not flagged:
        lines.append("No segment crossed the configured integrity thresholds.")
    else:
        for item in flagged:
            lines.append(f"- `{item['row']['segment_id']}`: {', '.join(item['issues'])}")
    approved_ground_jumps = [
        jump for jump in timeline_jumps
        if jump["owner"] and jump["owner"]["action"] == "approve_route"
        and jump["owner"]["segment_id"] not in progress.get("skipped_implausible_fallback", {})
    ]
    lines += [
        "", "## Cross-segment visible-gap audit", "",
        f"- Consecutive final-output jumps ≥500 m in the Japan time window: {len(timeline_jumps)}.",
        f"- Jumps inside approved ground-route segments: {len(approved_ground_jumps)}.",
        "- Jumps outside approved routes are retained review decisions or spans between sparse/unowned points; they are not polyline decode failures.", "",
    ]
    for key, group in sorted(owned_jump_groups.items(), key=lambda item: item[1]["max_distance"], reverse=True):
        owner = group["owner"]
        if owner:
            if owner["segment_id"] in progress.get("skipped_implausible_fallback", {}):
                label = "skipped implausible fallback"
            else:
                label = f"{owner['action']} / {owner['classification']}"
            lines.append(
                f"- `{key}` ({label}): {group['count']} jump(s), maximum {group['max_distance']/1000:.2f} km."
            )
        else:
            lines.append(
                f"- `{key}` (crosses multiple reviewed gaps or backup-only spans): {group['count']} jump(s), maximum {group['max_distance']/1000:.2f} km."
            )
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote {args.report} for {len(audits)} segments; {len(flagged)} flagged.")


if __name__ == "__main__":
    main()
