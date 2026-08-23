#!/usr/bin/env python3
"""Run private landmark/datum regression measurements without network access."""

import argparse
import json
from pathlib import Path

from footprint_convert import haversine
from footprint_reconstruct import load_thresholds, wgs84_to_gcj02


def measured_distance(case):
    source = tuple(case["source_coordinate"])
    target = tuple(case["target_coordinate"])
    transform = case.get("source_transform", "none")
    if transform == "wgs84_to_gcj02":
        source = wgs84_to_gcj02(*source)
    elif transform != "none":
        raise ValueError(f"{case['id']}: unsupported source_transform {transform!r}")
    return haversine(*source, *target)


def run_fixture(path, thresholds_path):
    fixture = json.loads(path.read_text(encoding="utf-8"))
    config = load_thresholds(thresholds_path)
    default_tolerance = config["footprint_landmark_regression"]["default_tolerance_meters"]
    results = []
    for case in fixture.get("cases", []):
        actual = measured_distance(case)
        expected = float(case["expected_distance_meters"])
        tolerance = float(case.get("tolerance_meters", default_tolerance))
        results.append({
            "id": case["id"], "actual_meters": actual, "expected_meters": expected,
            "error_meters": abs(actual - expected), "tolerance_meters": tolerance,
            "passed": abs(actual - expected) <= tolerance,
        })
    recommended = int(config["footprint_landmark_regression"]["recommended_fixture_count"])
    return results, len(fixture.get("landmarks", [])), recommended


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, default=Path("data/benchmarks/footprint-landmarks.json"))
    parser.add_argument("--thresholds", type=Path, default=Path("thresholds.json"))
    args = parser.parse_args()
    if not args.fixture.exists():
        raise SystemExit(f"Private fixture not found: {args.fixture}")
    results, landmarks, recommended = run_fixture(args.fixture, args.thresholds)
    for result in results:
        label = "PASS" if result["passed"] else "FAIL"
        print(f"{label} {result['id']}: {result['actual_meters']:.1f} m (expected {result['expected_meters']:.1f} ± {result['tolerance_meters']:.1f})")
    if landmarks < recommended:
        print(f"INCOMPLETE: {landmarks}/{recommended} independently verified landmarks; add reviewed anchors, do not invent them.")
    if not results or any(not item["passed"] for item in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
