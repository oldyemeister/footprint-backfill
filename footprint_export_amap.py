#!/usr/bin/env python3
"""Create a GCJ-02 display derivative of a canonical WGS84 Footprint CSV."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import tempfile
from collections import Counter
from pathlib import Path

from footprint_convert import FIELDS
from footprint_reconstruct import in_mainland_china_bounds, wgs84_to_gcj02


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input", type=Path, default=Path("outputs/final/current/footprint-full.csv"),
        help="canonical WGS84 CSV (read-only)",
    )
    parser.add_argument(
        "--output", type=Path, default=Path("outputs/final/display/footprint-amap.csv"),
        help="separate GCJ-02 display derivative",
    )
    parser.add_argument(
        "--report", type=Path, default=Path("outputs/final/display/footprint-amap-report.md"),
    )
    return parser.parse_args()


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_rows(path: Path):
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != FIELDS:
            raise ValueError(f"unexpected CSV schema: {reader.fieldnames}")
        return list(reader)


def classify_countries(coordinates):
    try:
        import reverse_geocoder
    except ImportError as exc:
        raise RuntimeError("install dependencies: python3 -m pip install -r requirements.txt") from exc
    return reverse_geocoder.search(coordinates, mode=1)


def write_atomic(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def main():
    args = arguments()
    if args.input.resolve() == args.output.resolve():
        raise ValueError("display output must not overwrite the canonical input")
    canonical_hash_before = sha256(args.input)
    rows = load_rows(args.input)
    coordinates = [(float(row["latitude"]), float(row["longitude"])) for row in rows]
    countries = classify_countries(coordinates)
    country_counts = Counter(result.get("cc", "") for result in countries)
    converted = 0
    for row, (lat, lon), country in zip(rows, coordinates, countries):
        # Reverse-geocoder distinguishes CN from HK, MO, TW, JP, etc.; the
        # established coordinate bounds add a second guard against bad shifts.
        if country.get("cc") != "CN" or not in_mainland_china_bounds(lat, lon):
            continue
        converted_lat, converted_lon = wgs84_to_gcj02(lat, lon)
        row["latitude"] = f"{converted_lat:.6f}"
        row["longitude"] = f"{converted_lon:.6f}"
        converted += 1
    write_atomic(args.output, rows)
    canonical_hash_after = sha256(args.input)
    if canonical_hash_after != canonical_hash_before:
        raise RuntimeError("canonical input changed during display export")
    output_hash = sha256(args.output)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        "\n".join([
            "# Amap/China-region display export", "",
            "This is a visualization derivative, not the canonical trajectory.", "",
            f"- Canonical input: `{args.input}` (WGS84)",
            f"- Display output: `{args.output}` (GCJ-02 for mainland-China-classified rows; otherwise unchanged)",
            f"- Total rows: {len(rows)}",
            f"- Converted rows: {converted}",
            f"- Unchanged rows: {len(rows) - converted}",
            f"- Canonical SHA-256 before/after: `{canonical_hash_before}` / `{canonical_hash_after}`",
            f"- Display SHA-256: `{output_hash}`", "",
            "Selection rule: offline nearest-country result must be `CN` and the coordinate must pass the project's mainland-China bounds. Hong Kong (`HK`), Macau (`MO`), Taiwan (`TW`), Japan (`JP`), and all other country results remain unchanged.", "",
            "Only `latitude` and `longitude` are transformed. Timestamps and all other Footprint fields are copied unchanged. This file compensates for GCJ-02 basemap rendering in Amap and mainland-China Apple Maps; it does not correct an error in the WGS84 source.", "",
            "Country-classification counts: `" + json.dumps(dict(sorted(country_counts.items())), ensure_ascii=False) + "`", "",
        ]),
        encoding="utf-8",
    )
    print(f"Wrote display export: {args.output} ({converted}/{len(rows)} rows converted)")
    print(f"Canonical SHA-256 unchanged: {canonical_hash_after}")


if __name__ == "__main__":
    main()
