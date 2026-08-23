#!/usr/bin/env python3
"""Surgical, review-gated repairs on an immutable Footprint trajectory CSV."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import tempfile
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import footprint_reconstruct as rt
from footprint_convert import FIELDS, haversine, load_backup, write_output


DEFAULT_RUN = Path("outputs/runs/2026-08-22-three-year-ground-only")
DEFAULT_BASE = Path("outputs/final/current/backUpData-all.csv")
DEFAULT_REPAIR_RUN = Path("outputs/runs/2026-08-22-photo-walking-repair")
REVIEW_FIELDS = [
    "block_id", "local_day", "origin_file", "destination_file",
    "origin_local_time", "destination_local_time", "mode", "source",
    "photo_count", "waypoint_count", "estimated_calls", "confidence",
    "action", "reason", "review_notes",
]
REVIEW_ACTIONS = {"approve_route", "skip", "pending"}
ANCHOR_REVIEW_FIELDS = [
    "file", "local_time", "dataTime", "latitude", "longitude",
    "nearest_existing_meters", "decision", "review_notes",
]


class BatchResponseError(RuntimeError):
    def __init__(self, message, request_body, response_body):
        super().__init__(message)
        self.request_body = request_body
        self.response_body = response_body


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    analyze = sub.add_parser("analyze", help="build an API-free repair checkpoint")
    analyze.add_argument("--base", type=Path, default=DEFAULT_BASE)
    analyze.add_argument("--source-state", type=Path, default=DEFAULT_RUN / "reconstruction_state.json")
    analyze.add_argument("--source-manifest", type=Path, default=DEFAULT_RUN / "interpolation_review.csv")
    analyze.add_argument("--source-progress", type=Path, default=DEFAULT_RUN / "routes_progress.json")
    analyze.add_argument("--feedback", type=Path, default=DEFAULT_RUN / "feedback.json")
    analyze.add_argument("--walking-date", action="append", default=[])
    analyze.add_argument("--walking-date-range", action="append", default=[])
    analyze.add_argument("--review", type=Path, default=DEFAULT_REPAIR_RUN / "walking_review.csv")
    analyze.add_argument("--anchor-review", type=Path, default=DEFAULT_REPAIR_RUN / "anchor_review.csv")
    analyze.add_argument("--state", type=Path, default=DEFAULT_REPAIR_RUN / "repair_state.json")
    analyze.add_argument("--report", type=Path, default=DEFAULT_REPAIR_RUN / "analysis_report.md")
    analyze.add_argument("--preview-geojson", type=Path, default=DEFAULT_REPAIR_RUN / "analysis_preview.geojson")
    analyze.add_argument("--thresholds", type=Path, default=Path("thresholds.json"))

    fetch = sub.add_parser("fetch", help="fetch approved WALK/TRANSIT repair batches")
    fetch.add_argument("--review", type=Path, default=DEFAULT_REPAIR_RUN / "walking_review.csv")
    fetch.add_argument("--state", type=Path, default=DEFAULT_REPAIR_RUN / "repair_state.json")
    fetch.add_argument("--progress", type=Path, default=DEFAULT_REPAIR_RUN / "routes_progress.json")
    fetch.add_argument("--report", type=Path, default=DEFAULT_REPAIR_RUN / "fetch_report.md")
    fetch.add_argument("--max-api-calls", type=int, required=True)
    fetch.add_argument("--acknowledge-80-percent", action="store_true")
    fetch.add_argument("--thresholds", type=Path, default=Path("thresholds.json"))

    final = sub.add_parser("finalize", help="write the reviewed full export without mutating the canonical base")
    final.add_argument("--base", type=Path, default=DEFAULT_BASE)
    final.add_argument("--review", type=Path, default=DEFAULT_REPAIR_RUN / "walking_review.csv")
    final.add_argument("--anchor-review", type=Path, default=DEFAULT_REPAIR_RUN / "anchor_review.csv")
    final.add_argument("--state", type=Path, default=DEFAULT_REPAIR_RUN / "repair_state.json")
    final.add_argument("--progress", type=Path, default=DEFAULT_REPAIR_RUN / "routes_progress.json")
    final.add_argument("--output", type=Path, default=Path("outputs/final/current/footprint-full.csv"))
    final.add_argument("--report", type=Path, default=Path("outputs/final/current/footprint-full-report.md"))
    final.add_argument("--audit-geojson", type=Path, default=Path("outputs/final/current/footprint-full-audit.geojson"))
    final.add_argument("--thresholds", type=Path, default=Path("thresholds.json"))
    return parser.parse_args()


def atomic_csv(path: Path, fields, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def atomic_output(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    os.close(fd)
    try:
        write_output(Path(temporary), rows)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def read_review(path: Path):
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != REVIEW_FIELDS:
            raise ValueError("walking review schema changed; restore all columns")
        rows = list(reader)
    if any(row["action"] not in REVIEW_ACTIONS for row in rows):
        raise ValueError("walking review contains an invalid action")
    return rows


def selected_local_dates(days, ranges):
    result = {date.fromisoformat(value) for value in days}
    for value in ranges:
        try:
            first_text, last_text = value.split(":", 1)
            first, last = date.fromisoformat(first_text), date.fromisoformat(last_text)
        except ValueError as exc:
            raise ValueError(f"invalid walking date range {value!r}; use START:END") from exc
        if last < first:
            raise ValueError(f"walking date range ends before it starts: {value}")
        current = first
        while current <= last:
            result.add(current)
            current += timedelta(days=1)
    if not result:
        raise ValueError("select at least one --walking-date or --walking-date-range")
    return {value.isoformat() for value in result}


def stable_id(*values):
    return hashlib.sha256("|".join(map(str, values)).encode()).hexdigest()[:16]


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def basename(value):
    return Path(value).name


def anchors_for_day(anchors, local_day):
    return sorted(
        (item for item in anchors if item["local_time"][:10] == local_day),
        key=lambda item: (item["dataTime"], item["source"]),
    )


def find_anchor(day_anchors, filename):
    matches = [item for item in day_anchors if basename(item["source"]) == basename(filename)]
    if len(matches) != 1:
        raise ValueError(f"expected one {filename} anchor on selected day; found {len(matches)}")
    return matches[0]


def anchors_between(day_anchors, first, second):
    if second["dataTime"] < first["dataTime"]:
        raise ValueError("mode block endpoints are reversed")
    return [item for item in day_anchors if first["dataTime"] <= item["dataTime"] <= second["dataTime"]]


def api_waypoints(anchors, separation_meters):
    if not anchors:
        return []
    selected = [anchors[0]]
    for item in anchors[1:-1]:
        if haversine(
            selected[-1]["latitude"], selected[-1]["longitude"],
            item["latitude"], item["longitude"],
        ) >= separation_meters:
            selected.append(item)
    if len(anchors) > 1 and anchors[-1] is not selected[-1]:
        selected.append(anchors[-1])
    return selected


def waypoint_batches(block_id, mode, waypoints, max_intermediates):
    if len(waypoints) < 2:
        return []
    if mode == "TRANSIT":
        points = [waypoints[0], waypoints[-1]]
        signature = [(item.get("source", ""), item["dataTime"], item["latitude"], item["longitude"]) for item in points]
        return [{"batch_id": stable_id(block_id, 0, mode, signature), "mode": mode, "points": points}]
    max_points = max_intermediates + 2
    result, start, number = [], 0, 0
    while start < len(waypoints) - 1:
        points = waypoints[start:start + max_points]
        signature = [(item.get("source", ""), item["dataTime"], item["latitude"], item["longitude"]) for item in points]
        result.append({"batch_id": stable_id(block_id, number, mode, signature), "mode": mode, "points": points})
        start += len(points) - 1
        number += 1
    return result


def chain_distance(points):
    return sum(
        haversine(a["latitude"], a["longitude"], b["latitude"], b["longitude"])
        for a, b in zip(points, points[1:])
    )


def interval_covered(first, second, blocks):
    return any(
        block["start"] <= first["dataTime"]
        and second["dataTime"] <= block["end"]
        for block in blocks
    )


def build_explicit_blocks(anchors, feedback, selected_dates, walking_policy):
    blocks = []
    for rule in feedback.get("mode_blocks", []):
        day = rule["local_day"]
        if day not in selected_dates:
            continue
        day_anchors = anchors_for_day(anchors, day)
        first = find_anchor(day_anchors, rule["origin_file"])
        second = find_anchor(day_anchors, rule["destination_file"])
        photos = anchors_between(day_anchors, first, second)
        mode = rule["mode"]
        block = {
            "block_id": rule["id"], "local_day": day, "mode": mode,
            "source": "confirmed_itinerary", "start": first["dataTime"], "end": second["dataTime"],
            "origin_file": first["source"], "destination_file": second["source"],
            "origin_local_time": first["local_time"], "destination_local_time": second["local_time"],
            "photo_sources": [item["source"] for item in photos],
            "action": rule.get("action", "pending"), "confidence": "confirmed",
            "reason": rule.get("note", "user-confirmed mode block"),
        }
        if mode in {"WALK", "TRANSIT"}:
            points = (
                [photos[0], photos[-1]] if mode == "TRANSIT"
                else api_waypoints(photos, float(walking_policy["min_api_waypoint_separation_meters"]))
            )
            block["waypoints"] = points
            block["batches"] = waypoint_batches(
                block["block_id"], mode, points,
                int(walking_policy["max_intermediate_waypoints"]),
            )
        else:
            block["waypoints"], block["batches"] = [], []
        blocks.append(block)
    return blocks


def manifest_by_pair(rows):
    return {
        (basename(row["origin_file"]), basename(row["destination_file"]), row["local_day"]): row
        for row in rows
    }


def build_auto_walking_blocks(anchors, manifest, selected_dates, explicit_blocks, model, walking_policy):
    by_pair = manifest_by_pair(manifest)
    result = []
    for day in sorted(selected_dates):
        day_anchors = anchors_for_day(anchors, day)
        groups, current = [], []

        def flush():
            nonlocal current
            if current:
                groups.append(current)
            current = []

        for first, second in zip(day_anchors, day_anchors[1:]):
            row = by_pair.get((basename(first["source"]), basename(second["source"]), day))
            gap = second["dataTime"] - first["dataTime"]
            distance = haversine(first["latitude"], first["longitude"], second["latitude"], second["longitude"])
            speed = distance / gap * 3.6 if gap > 0 else math.inf
            eligible = bool(
                row
                and not interval_covered(first, second, explicit_blocks)
                and row["action"] == "skip"
                and row["classification"] in {"short", "walking_or_idle"}
                and 0 < gap <= float(walking_policy["max_gap_seconds"])
                and distance <= float(walking_policy["max_leg_meters"])
                and speed <= float(model["thresholds_kmh"]["walk_max"])
            )
            if eligible:
                if not current:
                    current = [first]
                current.append(second)
            else:
                flush()
        flush()
        for photos in groups:
            points = api_waypoints(photos, float(walking_policy["min_api_waypoint_separation_meters"]))
            if len(points) < 2 or chain_distance(points) < float(walking_policy["min_session_chain_meters"]):
                continue
            block_id = "walk_" + stable_id(day, photos[0]["source"], photos[-1]["source"])
            result.append({
                "block_id": block_id, "local_day": day, "mode": "WALK",
                "source": "date_selected_candidate", "start": photos[0]["dataTime"], "end": photos[-1]["dataTime"],
                "origin_file": photos[0]["source"], "destination_file": photos[-1]["source"],
                "origin_local_time": photos[0]["local_time"], "destination_local_time": photos[-1]["local_time"],
                "photo_sources": [item["source"] for item in photos], "waypoints": points,
                "batches": waypoint_batches(block_id, "WALK", points, int(walking_policy["max_intermediate_waypoints"])),
                "action": "pending", "confidence": "medium",
                "reason": "walking-like gaps on a user-selected local date; requires review",
            })
    return result


def build_cached_repairs(anchors, manifest, feedback, source_progress):
    by_pair = manifest_by_pair(manifest)
    repairs = []
    for rule in feedback.get("segment_overrides", []):
        if not (rule.get("id") == "may11_daikoku_entry_drive" or rule.get("id", "").startswith("feb17_")):
            continue
        if rule.get("action") != "approve_route" or rule.get("proposed_mode") != "DRIVE":
            continue
        key = (basename(rule["origin_file"]), basename(rule["destination_file"]), rule["local_day"])
        row = by_pair.get(key)
        if not row:
            raise ValueError(f"cached repair rule is absent from source manifest: {rule['id']}")
        sid = row["segment_id"]
        if sid not in source_progress.get("routes", {}):
            raise ValueError(f"cached repair route is absent from source progress: {rule['id']}")
        day_anchors = anchors_for_day(anchors, rule["local_day"])
        first = find_anchor(day_anchors, rule["origin_file"])
        second = find_anchor(day_anchors, rule["destination_file"])
        repairs.append({
            "repair_id": rule["id"], "segment_id": sid, "local_day": rule["local_day"],
            "start": first["dataTime"], "end": second["dataTime"],
            "origin_file": first["source"], "destination_file": second["source"],
            "photo_sources": [item["source"] for item in anchors_between(day_anchors, first, second)],
        })
    return repairs


def review_rows(blocks):
    result = []
    for block in blocks:
        if block["mode"] not in {"WALK", "TRANSIT"}:
            continue
        result.append({
            "block_id": block["block_id"], "local_day": block["local_day"],
            "origin_file": block["origin_file"], "destination_file": block["destination_file"],
            "origin_local_time": block["origin_local_time"], "destination_local_time": block["destination_local_time"],
            "mode": block["mode"], "source": block["source"],
            "photo_count": len(block["photo_sources"]), "waypoint_count": len(block["waypoints"]),
            "estimated_calls": len(block["batches"]), "confidence": block["confidence"],
            "action": block["action"], "reason": block["reason"], "review_notes": "",
        })
    return result


def anchor_represented(anchor, rows, seconds, meters):
    return any(
        abs(row["dataTime"] - anchor["dataTime"]) <= seconds
        and haversine(anchor["latitude"], anchor["longitude"], row["latitude"], row["longitude"]) <= meters
        for row in rows
    )


def material_anchor_conflicts(anchors, rows, near_meters=3.0, conflict_meters=100.0):
    by_time = defaultdict(list)
    for row in rows:
        by_time[row["dataTime"]].append(row)
    result = []
    for anchor in anchors:
        same = by_time.get(anchor["dataTime"], [])
        if not same:
            continue
        nearest = min(
            haversine(anchor["latitude"], anchor["longitude"], row["latitude"], row["longitude"])
            for row in same
        )
        if nearest > conflict_meters and nearest > near_meters:
            result.append({
                "file": anchor["source"], "local_time": anchor["local_time"],
                "dataTime": anchor["dataTime"], "latitude": anchor["latitude"],
                "longitude": anchor["longitude"], "nearest_existing_meters": f"{nearest:.2f}",
                "decision": "pending", "review_notes": "",
            })
    return result


def read_anchor_review(path):
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != ANCHOR_REVIEW_FIELDS:
            raise ValueError("anchor review schema changed; restore all columns")
        rows = list(reader)
    if any(row["decision"] not in {"add", "skip", "pending"} for row in rows):
        raise ValueError("anchor review contains an invalid decision")
    return rows


def analyze(args):
    thresholds = rt.load_thresholds(args.thresholds)
    walking = thresholds["walking"]
    selected_dates = selected_local_dates(args.walking_date, args.walking_date_range)
    source_state = json.loads(args.source_state.read_text(encoding="utf-8"))
    anchors = source_state["anchors"]
    manifest = rt.read_manifest(args.source_manifest)
    source_progress = json.loads(args.source_progress.read_text(encoding="utf-8"))
    feedback = rt.load_feedback(args.feedback)
    explicit = build_explicit_blocks(anchors, feedback, selected_dates, walking)
    automatic = build_auto_walking_blocks(
        anchors, manifest, selected_dates, explicit, source_state["model"], walking
    )
    blocks = explicit + automatic
    repairs = build_cached_repairs(anchors, manifest, feedback, source_progress)
    review = review_rows(blocks)
    prior_review = {row["block_id"]: row for row in read_review(args.review)} if args.review.exists() else {}
    for row in review:
        prior = prior_review.get(row["block_id"])
        if prior:
            row["action"] = prior["action"]
            row["review_notes"] = prior["review_notes"]
    base = load_backup(args.base)
    old_anchors = [item for item in anchors if item["dataTime"] < source_state["cutoff"]]
    represented = sum(
        anchor_represented(
            item, base, int(walking["photo_anchor_duplicate_seconds"]),
            float(walking["photo_anchor_duplicate_meters"]),
        )
        for item in old_anchors
    )
    old_anchor_decisions = {
        (row["file"], row["dataTime"]): row for row in read_anchor_review(args.anchor_review)
    }
    conflicts = material_anchor_conflicts(
        old_anchors, base, float(walking["photo_anchor_duplicate_meters"]), 100.0
    )
    for row in conflicts:
        prior = old_anchor_decisions.get((row["file"], str(row["dataTime"])))
        if prior:
            row["decision"] = prior["decision"]
            row["review_notes"] = prior["review_notes"]
    state = {
        "version": 1, "base": str(args.base), "base_sha256": file_sha256(args.base),
        "cutoff": source_state["cutoff"],
        "selected_local_dates": sorted(selected_dates), "model": source_state["model"],
        "anchors": anchors, "blocks": blocks, "cached_repairs": repairs,
        "source_progress": str(args.source_progress), "thresholds": thresholds,
    }
    atomic_csv(args.review, REVIEW_FIELDS, review)
    atomic_csv(args.anchor_review, ANCHOR_REVIEW_FIELDS, conflicts)
    rt.atomic_json(args.state, state)
    preview_features = []
    for block in explicit:
        photos = [
            item for item in anchors
            if item["source"] in set(block["photo_sources"])
            and block["start"] <= item["dataTime"] <= block["end"]
        ]
        base_part = [row for row in base if block["start"] <= row["dataTime"] <= block["end"]]
        if len(photos) >= 2:
            preview_features.append(geojson_feature("photo_anchors_" + block["mode"].lower(), block["block_id"], photos))
        if len(base_part) >= 2:
            preview_features.append(geojson_feature("current_base", block["block_id"], base_part))
    args.preview_geojson.parent.mkdir(parents=True, exist_ok=True)
    args.preview_geojson.write_text(
        json.dumps({"type": "FeatureCollection", "features": preview_features}, indent=2) + "\n",
        encoding="utf-8",
    )
    approved = [row for row in review if row["action"] == "approve_route"]
    pending = [row for row in review if row["action"] == "pending"]
    lines = [
        "# Photo-preserving repair analysis", "",
        f"- Immutable base: `{args.base}` ({len(base)} rows)",
        f"- Selected local dates: {', '.join(sorted(selected_dates))}",
        f"- Valid pre-cutoff photo anchors: {len(old_anchors)}",
        f"- Already represented within 1 second / 3 metres: {represented}",
        f"- Missing protected photo anchors to add: {len(old_anchors) - represented}",
        f"- Same-timestamp anchors quarantined for material disagreement: {len(conflicts)}",
        f"- Cached DRIVE repair windows: {len(repairs)} (zero new calls)",
        f"- Confirmed WALK/TRANSIT blocks: {len(approved)}",
        f"- Pending date-selected walking blocks: {len(pending)}",
        f"- Approved paid-call estimate: {sum(int(row['estimated_calls']) for row in approved)}",
        f"- Pending additional-call estimate: {sum(int(row['estimated_calls']) for row in pending)}", "",
        "No API calls were made. Edit only the `action` and `review_notes` columns in the review CSV.", "",
        "## WALK/TRANSIT blocks", "",
        "| Block | Time | Mode | Source | Photos | Waypoints | Calls | Action |",
        "|---|---|---|---|---:|---:|---:|---|",
    ]
    for row in review:
        lines.append(
            f"| `{row['block_id']}` | {row['origin_local_time']}–{row['destination_local_time'][11:]} | "
            f"{row['mode']} | {row['source']} | {row['photo_count']} | {row['waypoint_count']} | "
            f"{row['estimated_calls']} | {row['action']} |"
        )
    lines += ["", "## Confirmed May 11 mode boundaries", "",
              "| Time | Mode | Action | Evidence |", "|---|---|---|---|"]
    for block in sorted(explicit, key=lambda item: item["start"]):
        lines.append(
            f"| {block['origin_local_time'][11:]}–{block['destination_local_time'][11:]} | "
            f"{block['mode']} | {block['action']} | {block['reason']} |"
        )
    lines += ["", "## Cached repairs", ""]
    lines += [
        "| Repair | Generated points | Maximum sampled gap | Endpoint residuals |",
        "|---|---:|---:|---:|",
    ]
    for item in repairs:
        day_anchors = anchors_for_day(anchors, item["local_day"])
        first = find_anchor(day_anchors, item["origin_file"])
        second = find_anchor(day_anchors, item["destination_file"])
        route = source_progress["routes"][item["segment_id"]]
        generated = rt.generated_points(
            first, second, route["geometry"], source_state["model"]["density"]["drive"],
            source_state["model"]["generated_step_type"],
        )
        sampled = [first, *generated, second]
        maximum = max(
            (haversine(a["latitude"], a["longitude"], b["latitude"], b["longitude"])
             for a, b in zip(sampled, sampled[1:])), default=0,
        )
        residuals = (
            haversine(first["latitude"], first["longitude"], *route["geometry"][0]),
            haversine(*route["geometry"][-1], second["latitude"], second["longitude"]),
        )
        lines.append(
            f"| `{item['repair_id']}` | {len(generated)} | {maximum:.1f} m | "
            f"{residuals[0]:.1f}/{residuals[1]:.1f} m |"
        )
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Analysis only: {len(review)} review blocks; {sum(int(r['estimated_calls']) for r in approved)} approved calls; {len(pending)} pending blocks.")


def batch_request_body(batch, now=None):
    points = batch["points"]
    def waypoint(item):
        return {"location": {"latLng": {"latitude": item["latitude"], "longitude": item["longitude"]}}}
    body = {
        "origin": waypoint(points[0]), "destination": waypoint(points[-1]),
        "travelMode": batch["mode"], "computeAlternativeRoutes": False,
        "polylineQuality": "HIGH_QUALITY", "polylineEncoding": "ENCODED_POLYLINE",
        "languageCode": "en-US", "units": "METRIC",
    }
    if batch["mode"] == "WALK":
        body["intermediates"] = [waypoint(item) for item in points[1:-1]]
    elif batch["mode"] == "TRANSIT":
        departure = (now or datetime.now(timezone.utc)) + timedelta(minutes=15)
        body["departureTime"] = departure.isoformat(timespec="seconds").replace("+00:00", "Z")
        body["transitPreferences"] = {
            "allowedTravelModes": ["BUS", "SUBWAY", "TRAIN", "LIGHT_RAIL", "RAIL"],
            "routingPreference": "LESS_WALKING",
        }
    return body


def parse_batch_response(batch, body, payload):
    routes = payload.get("routes") or []
    if not routes:
        raise rt.NoRouteError("Routes API returned no valid route", body, payload)
    route = routes[0]
    def malformed(message):
        raise BatchResponseError(message, body, payload)
    if batch["mode"] == "WALK":
        legs = route.get("legs") or []
        if len(legs) != len(batch["points"]) - 1:
            malformed(f"WALK response leg count mismatch: expected {len(batch['points']) - 1}, got {len(legs)}")
        parsed = []
        for leg in legs:
            encoded = (leg.get("polyline") or {}).get("encodedPolyline")
            if not isinstance(encoded, str):
                malformed("WALK response leg has no encoded polyline")
            try:
                geometry = rt.decode_polyline(encoded)
                unavailable = False
            except (TypeError, ValueError) as exc:
                # Google can snap two nearby waypoints onto the same pedestrian
                # node and return a valid zero-length, one-point leg. Preserve
                # the paid response but exclude that leg from interpolation.
                zero_length = (
                    leg.get("distanceMeters") in (None, 0)
                    and rt.route_duration_seconds(leg.get("duration", "0s")) == 0
                )
                if not zero_length:
                    malformed(f"WALK response leg polyline decode failed: {exc}")
                try:
                    geometry = rt.decode_polyline(encoded, minimum_points=1)
                except (TypeError, ValueError) as singleton_exc:
                    malformed(f"WALK response zero-length leg polyline decode failed: {singleton_exc}")
                unavailable = True
            parsed.append({
                "distance_meters": leg.get("distanceMeters"),
                "duration": leg.get("duration"),
                "geometry": geometry,
                "route_unavailable": unavailable,
            })
    else:
        encoded = (route.get("polyline") or {}).get("encodedPolyline")
        if not isinstance(encoded, str):
            malformed("TRANSIT response has no encoded polyline")
        try:
            geometry = rt.decode_polyline(encoded)
        except (TypeError, ValueError) as exc:
            malformed(f"TRANSIT response polyline decode failed: {exc}")
        parsed = [{
            "distance_meters": route.get("distanceMeters"), "duration": route.get("duration"),
            "geometry": geometry,
        }]
    return {"mode": batch["mode"], "legs": parsed, "request_body": body, "raw_response": payload}


def request_batch(batch, api_key):
    body = batch_request_body(batch)
    mask = "routes.distanceMeters,routes.duration,routes.polyline.encodedPolyline,routes.legs.distanceMeters,routes.legs.duration,routes.legs.polyline.encodedPolyline"
    request = urllib.request.Request(
        "https://routes.googleapis.com/directions/v2:computeRoutes",
        data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "X-Goog-Api-Key": api_key, "X-Goog-FieldMask": mask},
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        detail = exc.read(2000).decode("utf-8", "replace")
        raise RuntimeError(f"Routes API HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError(f"Routes API network failure: {exc}") from exc
    return parse_batch_response(batch, body, payload)


def walk_leg_plausibility(first, second, leg, plausibility_policy):
    straight = haversine(first["latitude"], first["longitude"], second["latitude"], second["longitude"])
    gap = second["dataTime"] - first["dataTime"]
    route_distance = float(leg.get("distance_meters") or 0)
    route_duration = rt.route_duration_seconds(leg.get("duration", "0s"))
    distance_ratio = route_distance / straight if straight > 0 else math.inf
    duration_ratio = route_duration / gap if gap > 0 else math.inf
    return {
        "straight_distance_meters": straight, "photo_gap_seconds": gap,
        "route_distance_meters": route_distance, "route_duration_seconds": route_duration,
        "distance_ratio": distance_ratio, "duration_ratio": duration_ratio,
        "route_unavailable": bool(leg.get("route_unavailable", False)),
        "implausible": (
            bool(leg.get("route_unavailable", False))
            or distance_ratio > float(plausibility_policy["max_route_to_straight_ratio"])
            or duration_ratio > float(plausibility_policy["max_route_duration_to_photo_gap_ratio"])
        ),
    }


def review_action_map(review):
    return {row["block_id"]: row["action"] for row in review}


def approved_batches(state, review):
    actions = review_action_map(review)
    return [
        (block, batch)
        for block in state["blocks"]
        if block["mode"] in {"WALK", "TRANSIT"} and actions.get(block["block_id"]) == "approve_route"
        for batch in block["batches"]
    ]


def write_fetch_report(path, progress, approved, status, remaining, limit, calls):
    accepted = sum(
        sum(not leg.get("plausibility", {}).get("implausible", False) for leg in route.get("legs", []))
        for route in progress.get("batch_routes", {}).values()
    )
    lines = [
        "# Photo-walking repair fetch report", "",
        f"- Status: **{status}**", f"- Calls this invocation: {calls}",
        f"- Cumulative API calls attempted: {progress.get('api_calls_total', 0)} / {limit}",
        f"- Approved batches: {len(approved)}", f"- Remaining batches: {remaining}",
        f"- Cached successful batches: {len(progress.get('batch_routes', {}))}",
        f"- Accepted route legs: {accepted}",
        f"- Implausible WALK legs excluded: {len(progress.get('skipped_implausible_walk', {}))}",
        f"- No-route batches: {len(progress.get('skipped_no_route', {}))}", "",
        f"- Malformed responses retained for diagnosis: {len(progress.get('malformed_responses', {}))}", "",
        "Paid responses are retained even when a leg is rejected; rejected WALK legs never fall back to another mode.",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def fetch(args):
    if args.max_api_calls <= 0:
        raise ValueError("--max-api-calls must be positive")
    thresholds = rt.load_thresholds(args.thresholds)
    plausibility = thresholds["fallback"]
    state = json.loads(args.state.read_text(encoding="utf-8"))
    review = read_review(args.review)
    pending = [row for row in review if row["action"] == "pending"]
    if pending:
        raise ValueError(f"{len(pending)} walking review rows remain pending")
    api_key = os.environ.get("GOOGLE_ROUTES_API_KEY")
    if not api_key:
        raise RuntimeError("GOOGLE_ROUTES_API_KEY is not set; no API calls were made")
    approved = approved_batches(state, review)
    progress = json.loads(args.progress.read_text(encoding="utf-8")) if args.progress.exists() else {
        "version": 1, "api_calls_total": 0, "warning_acknowledged": False,
        "batch_routes": {}, "skipped_no_route": {}, "skipped_implausible_walk": {},
        "malformed_responses": {},
    }
    progress.setdefault("batch_routes", {})
    progress.setdefault("skipped_no_route", {})
    progress.setdefault("skipped_implausible_walk", {})
    progress.setdefault("malformed_responses", {})
    progress.setdefault("api_calls_total", 0)
    progress.setdefault("warning_acknowledged", False)
    if args.acknowledge_80_percent:
        progress["warning_acknowledged"] = True
        rt.atomic_json(args.progress, progress)
    warning = max(1, math.ceil(args.max_api_calls * float(thresholds["budget"]["warning_fraction"])))
    calls = 0

    def remaining():
        return sum(
            batch["batch_id"] not in progress["batch_routes"]
            and batch["batch_id"] not in progress["skipped_no_route"]
            for _, batch in approved
        )

    def retain_route(block, batch, route):
        bid = batch["batch_id"]
        if batch["mode"] == "WALK":
            for index, leg in enumerate(route["legs"]):
                metrics = walk_leg_plausibility(batch["points"][index], batch["points"][index + 1], leg, plausibility)
                leg["plausibility"] = metrics
                if metrics["implausible"]:
                    leg_id = stable_id(bid, index)
                    progress["skipped_implausible_walk"][leg_id] = {
                        "block_id": block["block_id"], "batch_id": bid, "leg_index": index, **metrics,
                    }
        progress["batch_routes"][bid] = route
        progress["malformed_responses"].pop(bid, None)
        rt.atomic_json(args.progress, progress)

    for block, batch in approved:
        bid = batch["batch_id"]
        if bid in progress["batch_routes"] or bid in progress["skipped_no_route"]:
            continue
        if bid in progress["malformed_responses"]:
            cached = progress["malformed_responses"][bid]
            route = parse_batch_response(batch, cached["request_body"], cached["raw_response"])
            retain_route(block, batch, route)
            continue
        if progress["api_calls_total"] >= args.max_api_calls:
            rt.atomic_json(args.progress, progress)
            write_fetch_report(args.report, progress, approved, "hard call limit reached", remaining(), args.max_api_calls, calls)
            print(f"STOP: cumulative hard limit {args.max_api_calls} reached; {remaining()} batches remain.")
            return 76
        if progress["api_calls_total"] >= warning and not progress.get("warning_acknowledged", False):
            rt.atomic_json(args.progress, progress)
            write_fetch_report(args.report, progress, approved, "paused at 80% checkpoint", remaining(), args.max_api_calls, calls)
            print(f"PAUSED: {progress['api_calls_total']}/{args.max_api_calls} calls reached the 80% checkpoint.")
            return 75
        progress["api_calls_total"] += 1
        calls += 1
        rt.atomic_json(args.progress, progress)
        try:
            route = request_batch(batch, api_key)
        except rt.NoRouteError as exc:
            progress["skipped_no_route"][bid] = {
                "block_id": block["block_id"], "mode": batch["mode"],
                "request_body": exc.request_body, "raw_response": exc.response_body,
            }
            rt.atomic_json(args.progress, progress)
            continue
        except BatchResponseError as exc:
            progress["malformed_responses"][bid] = {
                "block_id": block["block_id"], "mode": batch["mode"], "error": str(exc),
                "request_body": exc.request_body, "raw_response": exc.response_body,
            }
            rt.atomic_json(args.progress, progress)
            write_fetch_report(args.report, progress, approved, "aborted on malformed route response", remaining(), args.max_api_calls, calls)
            raise
        except Exception:
            rt.atomic_json(args.progress, progress)
            write_fetch_report(args.report, progress, approved, "aborted on unexpected API failure", remaining(), args.max_api_calls, calls)
            raise
        retain_route(block, batch, route)
    write_fetch_report(args.report, progress, approved, "complete", 0, args.max_api_calls, calls)
    print(f"Fetched all approved repair batches; {calls} API calls this invocation.")
    return 0


def strict_additions(candidates, existing, seconds, meters):
    by_time = defaultdict(list)
    for row in existing:
        by_time[row["dataTime"]].append(row)
    kept = []
    for item in sorted(candidates, key=lambda row: row["dataTime"]):
        duplicate = any(
            haversine(item["latitude"], item["longitude"], row["latitude"], row["longitude"]) <= meters
            for timestamp in range(item["dataTime"] - seconds, item["dataTime"] + seconds + 1)
            for row in by_time.get(timestamp, [])
        )
        if duplicate:
            continue
        kept.append(item)
        by_time[item["dataTime"]].append(item)
    return kept


def row_key(row):
    return tuple(row[name] for name in FIELDS)


def route_points_for_block(block, progress, model):
    result = []
    for batch in block["batches"]:
        route = progress.get("batch_routes", {}).get(batch["batch_id"])
        if not route:
            continue
        if batch["mode"] == "WALK":
            for index, leg in enumerate(route["legs"]):
                if leg.get("plausibility", {}).get("implausible", False):
                    continue
                result.extend(rt.generated_points(
                    batch["points"][index], batch["points"][index + 1], leg["geometry"],
                    model["density"]["walk"], model["generated_step_type"],
                ))
        else:
            result.extend(rt.generated_points(
                batch["points"][0], batch["points"][-1], route["legs"][0]["geometry"],
                model["density"]["drive"], model["generated_step_type"],
            ))
    return result


def in_any_window(timestamp, windows):
    return any(first < timestamp < second for first, second, _ in windows)


def geojson_feature(kind, identifier, rows, properties=None):
    details = {"kind": kind, "id": identifier}
    details.update(properties or {})
    return {
        "type": "Feature", "properties": details,
        "geometry": {"type": "LineString", "coordinates": [[row["longitude"], row["latitude"]] for row in rows]},
    }


def geojson_points_feature(kind, identifier, rows, properties=None):
    details = {"kind": kind, "id": identifier}
    details.update(properties or {})
    return {
        "type": "Feature", "properties": details,
        "geometry": {"type": "MultiPoint", "coordinates": [[row["longitude"], row["latitude"]] for row in rows]},
    }


def block_audit_features(block, progress, model):
    """Render only proven route continuity; never connect skipped legs."""
    features = []
    for batch in block["batches"]:
        bid = batch["batch_id"]
        route = progress.get("batch_routes", {}).get(bid)
        if not route:
            features.append(geojson_points_feature(
                "candidate_gap", f"{block['block_id']}:{bid}", batch["points"],
                {"mode": batch["mode"], "status": "no_route"},
            ))
            continue
        if batch["mode"] == "WALK":
            for index, leg in enumerate(route["legs"]):
                first, second = batch["points"][index:index + 2]
                identifier = f"{block['block_id']}:{bid}:leg-{index}"
                plausibility = leg.get("plausibility", {})
                if plausibility.get("implausible", False):
                    status = "route_unavailable" if plausibility.get("route_unavailable", False) else "implausible"
                    features.append(geojson_points_feature(
                        "candidate_gap", identifier, [first, second],
                        {"mode": "WALK", "status": status},
                    ))
                    continue
                generated = rt.generated_points(
                    first, second, leg["geometry"], model["density"]["walk"], model["generated_step_type"],
                )
                features.append(geojson_feature(
                    "candidate", identifier, [first, *generated, second],
                    {"mode": "WALK", "status": "accepted"},
                ))
        else:
            generated = rt.generated_points(
                batch["points"][0], batch["points"][-1], route["legs"][0]["geometry"],
                model["density"]["drive"], model["generated_step_type"],
            )
            features.append(geojson_feature(
                "candidate", f"{block['block_id']}:{bid}",
                [batch["points"][0], *generated, batch["points"][-1]],
                {"mode": batch["mode"], "status": "accepted"},
            ))
    return features


def finalize(args):
    thresholds = rt.load_thresholds(args.thresholds)
    walking = thresholds["walking"]
    state = json.loads(args.state.read_text(encoding="utf-8"))
    review = read_review(args.review)
    pending = [row for row in review if row["action"] == "pending"]
    if pending:
        raise ValueError(f"{len(pending)} walking review rows remain pending")
    anchor_review = read_anchor_review(args.anchor_review)
    pending_anchors = [row for row in anchor_review if row["decision"] == "pending"]
    if pending_anchors:
        raise ValueError(f"{len(pending_anchors)} anchor review rows remain pending")
    if file_sha256(args.base) != state["base_sha256"]:
        raise ValueError("immutable base hash differs from the analyzed base; rerun repair analyze")
    progress = json.loads(args.progress.read_text(encoding="utf-8")) if args.progress.exists() else {"batch_routes": {}, "skipped_no_route": {}}
    actions = review_action_map(review)
    approved = [block for block in state["blocks"] if actions.get(block["block_id"]) == "approve_route"]
    for block in approved:
        for batch in block["batches"]:
            if batch["batch_id"] not in progress.get("batch_routes", {}) and batch["batch_id"] not in progress.get("skipped_no_route", {}):
                raise ValueError(f"approved repair batch has not been fetched: {batch['batch_id']}")
    base = load_backup(args.base)
    source_progress = json.loads(Path(state["source_progress"]).read_text(encoding="utf-8"))
    windows = [(item["start"], item["end"], item["repair_id"]) for item in state["cached_repairs"]]
    windows += [(item["start"], item["end"], item["block_id"]) for item in approved]
    retained = [row for row in base if not in_any_window(row["dataTime"], windows)]
    removed = len(base) - len(retained)
    generated = []
    candidate_audit_features = []
    for repair in state["cached_repairs"]:
        first = next(item for item in state["anchors"] if item["source"] == repair["origin_file"] and item["dataTime"] == repair["start"])
        second = next(item for item in state["anchors"] if item["source"] == repair["destination_file"] and item["dataTime"] == repair["end"])
        route = source_progress["routes"][repair["segment_id"]]
        repair_generated = rt.generated_points(first, second, route["geometry"], state["model"]["density"]["drive"], state["model"]["generated_step_type"])
        generated.extend(repair_generated)
        candidate_audit_features.append(geojson_feature(
            "candidate", repair["repair_id"], [first, *repair_generated, second],
            {"mode": "DRIVE", "status": "accepted"},
        ))
    for block in approved:
        generated.extend(route_points_for_block(block, progress, state["model"]))
        candidate_audit_features.extend(block_audit_features(block, progress, state["model"]))
    skipped_anchor_keys = {
        (row["file"], int(row["dataTime"])) for row in anchor_review if row["decision"] == "skip"
    }
    anchor_rows = [
        {key: value for key, value in item.items() if key in FIELDS}
        for item in state["anchors"]
        if item["dataTime"] < state["cutoff"]
        and (item["source"], item["dataTime"]) not in skipped_anchor_keys
    ]
    seconds = int(walking["photo_anchor_duplicate_seconds"])
    meters = float(walking["photo_anchor_duplicate_meters"])
    generated_kept = strict_additions(generated, retained, seconds, meters)
    anchors_kept = strict_additions(anchor_rows, retained + generated_kept, seconds, meters)
    merged = sorted(retained + generated_kept + anchors_kept, key=lambda row: row["dataTime"])
    post_base = [row for row in base if row["dataTime"] >= state["cutoff"]]
    post_output = [row for row in merged if row["dataTime"] >= state["cutoff"]]
    if post_base != post_output:
        raise RuntimeError("post-cutoff app rows changed; candidate rejected")
    outside_base = [row for row in base if not in_any_window(row["dataTime"], windows)]
    base_counts, merged_counts = Counter(map(row_key, outside_base)), Counter(map(row_key, merged))
    if any(merged_counts[key] < count for key, count in base_counts.items()):
        raise RuntimeError("a base row outside repair windows changed or disappeared")
    atomic_output(args.output, merged)
    features = []
    for first, second, identifier in windows:
        base_part = [row for row in base if first <= row["dataTime"] <= second]
        if base_part:
            features.append(geojson_points_feature(
                "base", identifier, base_part,
                {"status": "observations_only"},
            ))
    features.extend(candidate_audit_features)
    args.audit_geojson.parent.mkdir(parents=True, exist_ok=True)
    args.audit_geojson.write_text(json.dumps({"type": "FeatureCollection", "features": features}, indent=2) + "\n", encoding="utf-8")
    lines = [
        "# Full photo-preserving Footprint export", "",
        f"- Immutable base: `{args.base}` ({len(base)} rows)",
        f"- Candidate: `{args.output}` ({len(merged)} rows)",
        f"- Base rows removed inside replacement windows: {removed}",
        f"- Generated route points inserted: {len(generated_kept)}",
        f"- Protected photo anchors inserted: {len(anchors_kept)}",
        f"- Cached DRIVE repairs: {len(state['cached_repairs'])}",
        f"- Approved WALK/TRANSIT blocks: {len(approved)}",
        "- Flight interpolation added by this repair: 0",
        f"- Implausible WALK legs excluded: {len(progress.get('skipped_implausible_walk', {}))}",
        f"- No-route batches represented by anchors only: {len(progress.get('skipped_no_route', {}))}",
        "- Post-cutoff app rows: exact equality verified.",
        "- Rows outside replacement windows: preserved field-for-field.", "",
        "This is the review-gated full export. The canonical source file was not overwritten.",
    ]
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote full Footprint export {args.output}: {len(merged)} rows; canonical base unchanged.")


def main():
    args = arguments()
    rt.configure_thresholds(args.thresholds)
    if args.command == "analyze":
        analyze(args)
        return 0
    if args.command == "fetch":
        return fetch(args)
    if args.command == "finalize":
        finalize(args)
        return 0
    raise AssertionError(args.command)


if __name__ == "__main__":
    raise SystemExit(main())
