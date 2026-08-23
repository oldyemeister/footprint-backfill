#!/usr/bin/env python3
"""Toggle reviewed pre-app flight windows in an existing Footprint trajectory CSV."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path

from footprint_convert import haversine, load_backup, write_output
from footprint_reconstruct import DEFAULT_CUTOFF, parse_app_start, read_manifest, segment_id


DEFAULT_INCLUDE_FLIGHTS = True


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("data/source/backUpData-all-20260821.csv"))
    parser.add_argument(
        "--output", type=Path,
        default=Path("outputs/work/footprint-no-flights.csv"),
    )
    parser.add_argument("--manifest", type=Path, default=Path("outputs/runs/2026-08-22-three-year-ground-only/interpolation_review.csv"))
    parser.add_argument("--state", type=Path, default=Path("outputs/runs/2026-08-22-three-year-ground-only/reconstruction_state.json"))
    parser.add_argument(
        "--flight-decisions", type=Path,
        help="optional reviewed filename-pair overrides for missed/ambiguous flights",
    )
    parser.add_argument(
        "--benchmark", type=Path,
        help="optional known-good CSV whose rows replace source rows in a bounded old-era interval",
    )
    parser.add_argument(
        "--benchmark-from",
        help="inclusive ISO timestamp for benchmark replacement (required with --benchmark)",
    )
    parser.add_argument("--app-start", default=DEFAULT_CUTOFF)
    parser.add_argument(
        "--include-flights", action=argparse.BooleanOptionalAction,
        default=DEFAULT_INCLUDE_FLIGHTS,
        help="retain flight-window rows; use --no-include-flights to remove them",
    )
    parser.add_argument(
        "--report", type=Path,
        default=Path("outputs/work/footprint-flight-filter-report.md"),
    )
    parser.add_argument(
        "--break-long-jumps-meters", type=float,
        help="before the cutoff, set motion fields to a break marker at direct jumps at least this long",
    )
    return parser.parse_args()


def sha256(path: Path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def reviewed_flight_windows(manifest_path: Path, state_path: Path, cutoff: int,
                            decisions_path: Path | None = None):
    manifest = read_manifest(manifest_path)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    anchors = state["anchors"]
    by_id = {
        segment_id(first, second): (first, second)
        for first, second in zip(anchors, anchors[1:])
    }
    decisions = {}
    if decisions_path:
        payload = json.loads(decisions_path.read_text(encoding="utf-8"))
        for item in payload.get("flight_segments", []):
            key = (item["origin_file"], item["destination_file"])
            decisions[key] = item
    windows = []
    for row in manifest:
        first, second = by_id[row["segment_id"]]
        first_file = first.get("file", first.get("source"))
        second_file = second.get("file", second.get("source"))
        decision = decisions.get((first_file, second_file))
        auto_flight = row["classification"] == "flight" or row["action"] == "approve_flight"
        if not auto_flight and decision is None:
            continue
        # This filter is deliberately restricted to the old/pre-app period.
        if first["dataTime"] >= cutoff:
            continue
        treatment = decision.get("treatment", "remove_interior") if decision else "remove_interior"
        if treatment not in {"remove_interior", "break_only"}:
            raise ValueError(f"invalid flight treatment for {row['segment_id']}: {treatment}")
        windows.append({
            "segment_id": row["segment_id"],
            "local_day": row["local_day"],
            "action": row["action"],
            "origin_country": row["origin_country"],
            "destination_country": row["destination_country"],
            "start": first["dataTime"],
            "end": min(second["dataTime"], cutoff),
            "origin_file": first_file,
            "destination_file": second_file,
            "treatment": treatment,
            "reason": decision.get("reason", row["reason"]) if decision else row["reason"],
            "removed": 0,
        })
    return windows


def replace_with_benchmark(source_rows, benchmark_rows, start, cutoff):
    """Use known-good rows verbatim in [start, cutoff), retaining source outside it."""
    kept_source = [r for r in source_rows if not start <= r["dataTime"] < cutoff]
    selected_benchmark = [r for r in benchmark_rows if start <= r["dataTime"] < cutoff]
    combined = kept_source + selected_benchmark
    combined.sort(key=lambda row: row["dataTime"])
    return combined, len(source_rows) - len(kept_source), len(selected_benchmark)


def mark_window_arrivals_disconnected(rows, windows):
    """Break motion at the first retained row at/after each flight arrival."""
    marked = []
    for window in windows:
        arrival = next((row for row in rows if row["dataTime"] >= window["end"]), None)
        if arrival is None:
            continue
        arrival["distance"] = 0.0
        arrival["speed"] = -1.0
        arrival["heading"] = 0.0
        marked.append({
            "segment_id": window["segment_id"],
            "arrival_time": arrival["dataTime"],
        })
    return marked


def atomic_write(path: Path, rows):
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


def break_long_pre_cutoff_jumps(rows, cutoff, threshold):
    """Mark old-era unconnected geographic jumps as discontinuities in Footprint fields."""
    broken = []
    if threshold is None:
        return broken
    if threshold <= 0:
        raise ValueError("--break-long-jumps-meters must be positive")
    for first, second in zip(rows, rows[1:]):
        if second["dataTime"] >= cutoff:
            continue
        distance = haversine(
            first["latitude"], first["longitude"], second["latitude"], second["longitude"]
        )
        if distance < threshold:
            continue
        second["distance"] = 0.0
        second["speed"] = -1.0
        second["heading"] = 0.0
        broken.append({"destination_time": second["dataTime"], "distance_meters": distance})
    return broken


def main():
    args = arguments()
    if args.input.resolve() == args.output.resolve():
        raise ValueError("refusing to overwrite the source; choose a separate --output")
    source_hash_before = sha256(args.input)
    cutoff = parse_app_start(args.app_start)
    if bool(args.benchmark) != bool(args.benchmark_from):
        raise ValueError("--benchmark and --benchmark-from must be provided together")
    broken_jumps = []
    benchmark_source_removed = 0
    benchmark_rows_added = 0
    original_source_rows = 0
    if args.include_flights:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(args.input, args.output)
        windows = []
        removed = 0
        rows = load_backup(args.output)
    else:
        rows = load_backup(args.input)
        original_source_rows = len(rows)
        if args.benchmark:
            benchmark_start = parse_app_start(args.benchmark_from)
            rows, benchmark_source_removed, benchmark_rows_added = replace_with_benchmark(
                rows, load_backup(args.benchmark), benchmark_start, cutoff
            )
        windows = reviewed_flight_windows(
            args.manifest, args.state, cutoff, args.flight_decisions
        )
        kept = []
        for row in rows:
            owner = next(
                (window for window in windows
                 if window["treatment"] == "remove_interior"
                 and window["start"] < row["dataTime"] < window["end"]),
                None,
            )
            if owner is None:
                kept.append(row)
            else:
                owner["removed"] += 1
        removed = len(rows) - len(kept)
        rows = kept
        arrival_breaks = mark_window_arrivals_disconnected(rows, windows)
        broken_jumps = break_long_pre_cutoff_jumps(
            rows, cutoff, args.break_long_jumps_meters
        )
        atomic_write(args.output, rows)
    source_hash_after = sha256(args.input)
    if source_hash_after != source_hash_before:
        raise RuntimeError("source file changed during filtering")
    output_hash = sha256(args.output)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Pre-May-29 flight filter report", "",
        f"- Source: `{args.input}`",
        f"- Output: `{args.output}`",
        f"- Cutoff: `{args.app_start}` ({cutoff} Unix seconds)",
        f"- Toggle: `{'include' if args.include_flights else 'exclude'}` flights",
        f"- Original source rows: {original_source_rows if not args.include_flights else len(rows)}",
        f"- Hybrid rows before flight removal: {len(rows) + removed}",
        f"- Source rows replaced by benchmark: {benchmark_source_removed}",
        f"- Known-good benchmark rows inserted: {benchmark_rows_added}",
        f"- Removed strict-interior flight-window rows: {removed}",
        f"- Flight-window arrivals marked disconnected: {len(arrival_breaks) if not args.include_flights else 0}",
        f"- Pre-cutoff direct jumps marked disconnected (`distance=0`, `speed=-1`, `heading=0`): {len(broken_jumps)}",
        f"- Output rows: {len(rows)}",
        f"- Source SHA-256 unchanged: `{source_hash_after}`",
        f"- Output SHA-256: `{output_hash}`", "",
        "Photo endpoints are retained as factual anchors. Long-jump break markers remove flight distance/motion from Footprint fields; a generic viewer that ignores those fields and blindly joins coordinates can still draw a line because the schema has no track ID.", "",
        "## Broken long-jump transitions", "",
    ]
    if broken_jumps:
        for jump in broken_jumps:
            lines.append(
                f"- Arrival `{jump['destination_time']}`: {jump['distance_meters']/1000:.1f} km direct transition marked disconnected."
            )
    else:
        lines.append("- None.")
    lines += ["", "## Reviewed windows", ""]
    if windows:
        for window in windows:
            lines.append(
                f"- `{window['segment_id']}` ({window['local_day']}, {window['origin_country']}→{window['destination_country']}, treatment `{window['treatment']}`): {window['removed']} rows removed; {window['reason']}."
            )
    else:
        lines.append("- Flight rows retained; no windows filtered.")
    lines.append("")
    args.report.write_text("\n".join(lines), encoding="utf-8")
    print(f"Wrote {args.output}: {removed} flight-window rows removed; {len(rows)} rows retained")
    print(f"Source SHA-256 unchanged: {source_hash_after}")


if __name__ == "__main__":
    main()
