#!/usr/bin/env python3
"""Compare cached route vertices with WGS84 OpenStreetMap road geometry."""

from __future__ import annotations

import argparse
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from footprint_reconstruct import gcj02_to_wgs84_exact


EARTH_RADIUS_M = 6_371_000.0
MAJOR_HIGHWAYS = "motorway|motorway_link|trunk|trunk_link|primary|primary_link|secondary|tertiary"


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("segment_id")
    parser.add_argument("--progress", type=Path, default=Path("outputs/runs/2026-08-22-three-year-ground-only/routes_progress.json"))
    parser.add_argument("--samples", type=int, default=19)
    parser.add_argument("--radius-meters", type=int, default=1000)
    parser.add_argument("--individual-queries", action="store_true")
    parser.add_argument("--query-delay-seconds", type=float, default=2.0)
    parser.add_argument("--retries", type=int, default=3)
    parser.add_argument("--overpass", default="https://overpass-api.de/api/interpreter")
    parser.add_argument("--report", type=Path, default=Path("outputs/work/footprint-osm-comparison.md"))
    parser.add_argument("--cache", type=Path, default=Path("outputs/runs/2026-08-22-three-year-ground-only/osm_coordinate_comparison.json"))
    return parser.parse_args()


def local_xy(point, origin):
    lat, lon = map(math.radians, point)
    origin_lat, origin_lon = map(math.radians, origin)
    return (
        (lon - origin_lon) * math.cos(origin_lat) * EARTH_RADIUS_M,
        (lat - origin_lat) * EARTH_RADIUS_M,
    )


def point_segment_distance(point, first, second):
    ax, ay = local_xy(first, point)
    bx, by = local_xy(second, point)
    dx, dy = bx - ax, by - ay
    if dx == dy == 0:
        return math.hypot(ax, ay)
    fraction = max(0.0, min(1.0, -(ax * dx + ay * dy) / (dx * dx + dy * dy)))
    return math.hypot(ax + fraction * dx, ay + fraction * dy)


def nearest_road(point, ways):
    best = None
    for way in ways:
        geometry = way.get("geometry") or []
        for first, second in zip(geometry, geometry[1:]):
            distance = point_segment_distance(
                point, (first["lat"], first["lon"]), (second["lat"], second["lon"])
            )
            if best is None or distance < best[0]:
                tags = way.get("tags") or {}
                best = (distance, way.get("id"), tags.get("name:en") or tags.get("name") or tags.get("ref") or "unnamed", tags.get("highway", ""))
    return best


def percentile(values, fraction):
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    low, high = math.floor(position), math.ceil(position)
    if low == high:
        return ordered[low]
    return ordered[low] * (high - position) + ordered[high] * (position - low)


def main():
    args = arguments()
    progress = json.loads(args.progress.read_text(encoding="utf-8"))
    route = progress["routes"].get(args.segment_id)
    if not route:
        raise ValueError(f"uncached segment: {args.segment_id}")
    geometry = route["geometry"]
    if args.samples < 3:
        raise ValueError("--samples must be at least 3")
    # Exclude pass-through endpoints; sample 5% through 95% of the cached path.
    fractions = [.05 + .90 * index / (args.samples - 1) for index in range(args.samples)]
    samples = [geometry[round(fraction * (len(geometry) - 1))] for fraction in fractions]
    converted = [gcj02_to_wgs84_exact(*point) for point in samples]
    def overpass(query):
        for attempt in range(args.retries):
            request = urllib.request.Request(
                args.overpass,
                data=urllib.parse.urlencode({"data": query}).encode(),
                headers={"User-Agent": "footprint-route-datum-audit/1.0"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=180) as response:
                    return json.load(response)
            except (urllib.error.HTTPError, urllib.error.URLError,
                    TimeoutError, ConnectionError) as error:
                if attempt + 1 == args.retries:
                    raise
                delay = args.query_delay_seconds * (2 ** attempt)
                print(f"Overpass attempt {attempt + 1} failed ({error}); retrying in {delay:g}s")
                time.sleep(delay)

    if args.individual_queries:
        elements = {}
        timestamps = []
        for index, (lat, lon) in enumerate(samples):
            if index:
                time.sleep(args.query_delay_seconds)
            clause = f'way(around:{args.radius_meters},{lat:.7f},{lon:.7f})[highway~"^({MAJOR_HIGHWAYS})$"];'
            partial = overpass(f"[out:json][timeout:60];{clause}out tags geom;")
            timestamps.append(partial.get("osm3s", {}).get("timestamp_osm_base"))
            for element in partial.get("elements", []):
                elements[(element.get("type"), element.get("id"))] = element
        payload = {"elements": list(elements.values()), "osm3s": {"timestamp_osm_base": max(filter(None, timestamps), default=None)}}
    else:
        clauses = "\n".join(
            f'way(around:{args.radius_meters},{lat:.7f},{lon:.7f})[highway~"^({MAJOR_HIGHWAYS})$"];'
            for lat, lon in samples
        )
        payload = overpass(f"[out:json][timeout:120];(\n{clauses}\n);out tags geom;")
    ways = [element for element in payload.get("elements", []) if element.get("type") == "way" and len(element.get("geometry") or []) >= 2]
    if not ways:
        raise RuntimeError("Overpass returned no major-road geometry")
    comparisons = []
    for fraction, raw, corrected in zip(fractions, samples, converted):
        raw_nearest = nearest_road(raw, ways)
        corrected_nearest = nearest_road(corrected, ways)
        comparisons.append({
            "fraction": fraction, "raw": raw, "corrected": corrected,
            "raw_distance_m": raw_nearest[0], "raw_way_id": raw_nearest[1],
            "raw_way_name": raw_nearest[2], "raw_highway": raw_nearest[3],
            "corrected_distance_m": corrected_nearest[0], "corrected_way_id": corrected_nearest[1],
            "corrected_way_name": corrected_nearest[2], "corrected_highway": corrected_nearest[3],
        })
    raw_distances = [item["raw_distance_m"] for item in comparisons]
    corrected_distances = [item["corrected_distance_m"] for item in comparisons]
    raw_wins = sum(raw < corrected for raw, corrected in zip(raw_distances, corrected_distances))
    corrected_wins = sum(corrected < raw for raw, corrected in zip(raw_distances, corrected_distances))
    raw_median = percentile(raw_distances, .5)
    corrected_median = percentile(corrected_distances, .5)
    decision = "inconclusive"
    if corrected_wins >= math.ceil(args.samples * .75) and corrected_median + 50 < raw_median and corrected_median < raw_median * .5:
        decision = "interior_geometry_is_gcj02_shifted"
    elif raw_wins >= math.ceil(args.samples * .75) and raw_median + 50 < corrected_median and raw_median < corrected_median * .5:
        decision = "raw_geometry_is_wgs84"
    result = {
        "segment_id": args.segment_id,
        "overpass_endpoint": args.overpass,
        "osm_timestamp": payload.get("osm3s", {}).get("timestamp_osm_base"),
        "sample_count": args.samples,
        "road_way_count": len(ways),
        "raw_median_m": raw_median,
        "corrected_median_m": corrected_median,
        "raw_p75_m": percentile(raw_distances, .75),
        "corrected_p75_m": percentile(corrected_distances, .75),
        "raw_wins": raw_wins, "corrected_wins": corrected_wins,
        "decision": decision, "comparisons": comparisons,
    }
    args.cache.parent.mkdir(parents=True, exist_ok=True)
    args.cache.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = [
        "# OSM WGS84 route-coordinate comparison", "",
        f"- Segment: `{args.segment_id}`",
        f"- OSM data timestamp: {result['osm_timestamp']}",
        f"- Interior samples: {args.samples}; nearby major-road ways: {len(ways)}",
        f"- Raw median nearest-road distance: {raw_median:.1f} m; p75: {result['raw_p75_m']:.1f} m",
        f"- GCJ→WGS median nearest-road distance: {corrected_median:.1f} m; p75: {result['corrected_p75_m']:.1f} m",
        f"- Per-sample wins: raw {raw_wins}; converted {corrected_wins}",
        f"- Decision: **{decision}**", "",
        "| Route fraction | Raw → OSM | Converted → OSM | Raw nearest road | Converted nearest road |",
        "|---:|---:|---:|---|---|",
    ]
    for item in comparisons:
        lines.append(
            f"| {item['fraction']:.0%} | {item['raw_distance_m']:.1f} m | {item['corrected_distance_m']:.1f} m | "
            f"{item['raw_way_name']} (`{item['raw_way_id']}`) | {item['corrected_way_name']} (`{item['corrected_way_id']}`) |"
        )
    lines += ["", "OpenStreetMap data © OpenStreetMap contributors, ODbL. No paid API was used.", ""]
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({key: value for key, value in result.items() if key != "comparisons"}, indent=2))


if __name__ == "__main__":
    main()
