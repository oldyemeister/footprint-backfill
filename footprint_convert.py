#!/usr/bin/env python3
"""Convert photo EXIF locations to Footprint CSV and merge a Footprint backup."""

from __future__ import annotations

import argparse
import bisect
import csv
import math
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path


FIELDS = [
    "dataTime", "locType", "longitude", "latitude", "heading", "accuracy",
    "speed", "distance", "isBackForeground", "stepType", "altitude",
]
PHOTO_EXTENSIONS = {
    ".jpg", ".jpeg", ".heic", ".heif", ".png", ".tif", ".tiff", ".dng",
}
DATE_FORMATS = ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d")
DEFAULT_APP_START = "2026-05-29T00:00:00+08:00"


def arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert photo locations and merge them with a Footprint backup."
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--photos", type=Path, help="photo directory (read recursively with exiftool)")
    source.add_argument("--exif-csv", type=Path, help="CSV previously exported by exiftool")
    parser.add_argument("--backup", type=Path, required=True, help="existing Footprint CSV")
    parser.add_argument("--output", type=Path, default=Path("merged_output.csv"))
    parser.add_argument("--report", type=Path, default=Path("processing_report.md"))
    parser.add_argument("--timezone-table", type=Path, help="CSV columns: start,end,offset")
    parser.add_argument(
        "--missing-offset", default="+00:00", metavar="±HH:MM",
        help="explicit fallback for missing EXIF offsets (default: +00:00; always reported)",
    )
    parser.add_argument("--accuracy", type=float, default=35.0)
    parser.add_argument(
        "--photo-dedup-seconds", type=int, default=600,
        help="collapse nearby photo points within this time window (default: 600)",
    )
    parser.add_argument(
        "--photo-dedup-meters", type=float, default=20.0,
        help="collapse nearby photo points within this radius (default: 20)",
    )
    parser.add_argument("--duplicate-seconds", type=int, default=60)
    parser.add_argument("--duplicate-meters", type=float, default=100.0)
    parser.add_argument(
        "--app-start", default=DEFAULT_APP_START, metavar="ISO_DATETIME",
        help=(
            "start of app-measured data; photo points before this instant are old and "
            "photo points at/after it are omitted (default: %(default)s)"
        ),
    )
    return parser.parse_args()


def parse_app_start(value: str) -> int:
    """Parse an unambiguous ISO 8601 cutoff and return its Unix timestamp."""
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(
            f"invalid --app-start {value!r}; expected ISO 8601 with an offset"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("--app-start must include a UTC offset, for example +08:00")
    return int(parsed.timestamp())


def parse_offset(value: str) -> timezone:
    value = value.strip()
    if len(value) != 6 or value[0] not in "+-" or value[3] != ":":
        raise ValueError(f"invalid timezone offset {value!r}; expected ±HH:MM")
    hours, minutes = int(value[1:3]), int(value[4:6])
    if hours > 23 or minutes > 59:
        raise ValueError(f"invalid timezone offset {value!r}")
    sign = 1 if value[0] == "+" else -1
    return timezone(sign * timedelta(hours=hours, minutes=minutes))


def parse_local_datetime(value: str) -> datetime:
    value = value.strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            pass
    raise ValueError(f"unsupported date/time {value!r}")


def load_timezone_table(path: Path | None) -> list[tuple[datetime, datetime, str]]:
    if path is None:
        return []
    ranges = []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None or set(reader.fieldnames) != {"start", "end", "offset"}:
            raise ValueError("timezone table must have exactly: start,end,offset")
        for line, row in enumerate(reader, 2):
            start = parse_local_datetime(row["start"])
            end = parse_local_datetime(row["end"])
            if len(row["end"].strip()) == 10:
                end += timedelta(days=1) - timedelta(microseconds=1)
            parse_offset(row["offset"])
            if end < start:
                raise ValueError(f"timezone table line {line}: end precedes start")
            ranges.append((start, end, row["offset"].strip()))
    return ranges


def timezone_for(dt: datetime, offset: str, ranges, fallback: str) -> tuple[timezone, str]:
    offset = (offset or "").strip()
    if offset:
        return parse_offset(offset), "exif"
    matches = [item for item in ranges if item[0] <= dt <= item[1]]
    if len(matches) > 1:
        raise ValueError(f"overlapping timezone-table ranges match {dt}")
    if matches:
        return parse_offset(matches[0][2]), "table"
    return parse_offset(fallback), "fallback"


def finite_float(value, default=None):
    try:
        result = float(str(value).strip())
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6_371_000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * radius * math.asin(min(1.0, math.sqrt(a)))


def photo_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        raise ValueError(f"photo directory does not exist: {directory}")
    return sorted(p for p in directory.rglob("*") if p.is_file() and p.suffix.lower() in PHOTO_EXTENSIONS)


def extract_exif(directory: Path, file_count: int) -> list[dict[str, str]]:
    if not file_count:
        return []
    command = [
        "exiftool", "-csv", "-n", "-GPSLatitude", "-GPSLongitude", "-GPSAltitude",
        "-GPSAltitudeRef", "-GPSImgDirection", "-GPSSpeed", "-GPSSpeedRef",
        "-GPSDateStamp", "-GPSTimeStamp", "-DateTimeOriginal", "-OffsetTimeOriginal", "-r",
    ]
    for extension in sorted(PHOTO_EXTENSIONS):
        command.extend(("-ext", extension[1:]))
    command.append(str(directory))
    try:
        result = subprocess.run(command, check=True, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise RuntimeError("exiftool is required for --photos (brew install exiftool)") from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"exiftool failed: {exc.stderr.strip()}") from exc
    return list(csv.DictReader(result.stdout.splitlines()))


def load_exif_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def get_tag(row, name: str) -> str:
    return (row.get(name) or row.get(name + "#") or "").strip()


def speed_meters_per_second(row) -> float:
    raw = finite_float(get_tag(row, "GPSSpeed"))
    if raw is None:
        return -1.0
    reference = get_tag(row, "GPSSpeedRef").upper()
    if reference in ("K", "KM/H", "KPH", ""):
        return raw / 3.6
    if reference in ("M", "MPH"):
        return raw * 0.44704
    if reference in ("N", "KNOTS"):
        return raw * 0.514444
    return -1.0


def convert_photos(exif_rows, accuracy, ranges, fallback):
    converted = []
    skipped = Counter()
    missing_offsets = []
    for row in exif_rows:
        source = get_tag(row, "SourceFile") or "(unknown file)"
        lat = finite_float(get_tag(row, "GPSLatitude"))
        lon = finite_float(get_tag(row, "GPSLongitude"))
        if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            skipped["no or invalid GPS data"] += 1
            continue
        raw_date = get_tag(row, "DateTimeOriginal")
        try:
            local_dt = parse_local_datetime(raw_date)
        except ValueError:
            skipped["missing or invalid DateTimeOriginal"] += 1
            continue
        try:
            tz, tz_source = timezone_for(
                local_dt, get_tag(row, "OffsetTimeOriginal"), ranges, fallback
            )
        except ValueError:
            skipped["invalid timezone offset"] += 1
            continue
        if tz_source == "fallback":
            missing_offsets.append({
                "file": source, "date": raw_date, "latitude": lat, "longitude": lon,
                "offset": fallback,
            })
        altitude = finite_float(get_tag(row, "GPSAltitude"), 0.0)
        altitude_ref = get_tag(row, "GPSAltitudeRef").lower()
        if altitude_ref in ("1", "below sea level") and altitude > 0:
            altitude = -altitude
        heading = finite_float(get_tag(row, "GPSImgDirection"), 0.0)
        converted.append({
            "dataTime": int(local_dt.replace(tzinfo=tz).timestamp()), "locType": 1,
            "longitude": lon, "latitude": lat, "heading": heading, "accuracy": accuracy,
            "speed": speed_meters_per_second(row), "distance": 0.0,
            "isBackForeground": 1, "stepType": 0, "altitude": altitude,
        })
    return converted, skipped, missing_offsets


def load_backup(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != FIELDS:
            raise ValueError(
                "backup schema differs from the verified Footprint schema\n"
                f"expected: {FIELDS}\nactual:   {reader.fieldnames}"
            )
        result = []
        for line, row in enumerate(reader, 2):
            try:
                parsed = {name: row[name] for name in FIELDS}
                parsed["dataTime"] = int(row["dataTime"])
                for name in ("longitude", "latitude", "heading", "accuracy", "speed", "distance", "altitude"):
                    parsed[name] = float(row[name])
                for name in ("locType", "isBackForeground", "stepType"):
                    parsed[name] = int(row[name])
                if not (-90 <= parsed["latitude"] <= 90 and -180 <= parsed["longitude"] <= 180):
                    raise ValueError("coordinates out of range")
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"invalid backup row {line}: {exc}") from exc
            result.append(parsed)
    return result


def remove_backup_duplicates(photo_rows, backup_rows, seconds, meters):
    by_time = sorted(backup_rows, key=lambda row: row["dataTime"])
    times = [row["dataTime"] for row in by_time]
    kept, duplicates = [], 0
    for photo in sorted(photo_rows, key=lambda row: row["dataTime"]):
        left = bisect.bisect_left(times, photo["dataTime"] - seconds)
        right = bisect.bisect_right(times, photo["dataTime"] + seconds)
        duplicate = any(
            haversine(photo["latitude"], photo["longitude"], row["latitude"], row["longitude"]) <= meters
            for row in by_time[left:right]
        )
        if duplicate:
            duplicates += 1
        else:
            kept.append(photo)
    return kept, duplicates


def remove_nearby_photo_duplicates(photo_rows, seconds, meters):
    """Keep the earliest point in a short, spatially compact photo burst."""
    kept = []
    duplicates = 0
    for photo in sorted(photo_rows, key=lambda row: row["dataTime"]):
        duplicate = False
        for prior in reversed(kept):
            if photo["dataTime"] - prior["dataTime"] > seconds:
                break
            if haversine(
                photo["latitude"], photo["longitude"],
                prior["latitude"], prior["longitude"],
            ) <= meters:
                duplicate = True
                break
        if duplicate:
            duplicates += 1
        else:
            kept.append(photo)
    return kept, duplicates


def recompute_distances(rows):
    rows.sort(key=lambda row: row["dataTime"])
    for index, row in enumerate(rows):
        row["distance"] = 0.0 if index == 0 else haversine(
            rows[index - 1]["latitude"], rows[index - 1]["longitude"],
            row["latitude"], row["longitude"],
        )


def write_output(path: Path, rows):
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({
                "dataTime": row["dataTime"], "locType": row["locType"],
                "longitude": f'{row["longitude"]:.6f}', "latitude": f'{row["latitude"]:.6f}',
                "heading": f'{row["heading"]:.6f}', "accuracy": f'{row["accuracy"]:.6f}',
                "speed": f'{row["speed"]:.6f}', "distance": f'{row["distance"]:.6f}',
                "isBackForeground": row["isBackForeground"], "stepType": row["stepType"],
                "altitude": f'{row["altitude"]:.6f}',
            })


def display_time(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def write_report(path, args, app_start, total_photos, converted_count, skipped, missing, new_photo_count, photo_duplicate_count, duplicate_count, backup_count, old_backup_count, rows, source_note):
    skipped_total = sum(skipped.values())
    lines = [
        "# Footprint processing report", "", f"- Photo source: {source_note}",
        f"- Total photos processed: {total_photos}",
        f"- Photos with usable GPS and timestamps: {converted_count}",
        f"- Photos skipped: {skipped_total}",
    ]
    for reason, count in sorted(skipped.items()):
        lines.append(f"  - {reason}: {count}")
    lines += [
        f"- Existing backup records loaded: {backup_count}",
        f"- Old backup records (before app start): {old_backup_count}",
        f"- New backup records (at/after app start): {backup_count - old_backup_count}",
        f"- New-period photo records omitted: {new_photo_count}",
        f"- Photo records skipped as nearby photo duplicates: {photo_duplicate_count}",
        f"- Photo records skipped as backup duplicates: {duplicate_count}",
        f"- Final merged record count: {len(rows)}",
        f"- Final time range: {display_time(rows[0]['dataTime']) + ' to ' + display_time(rows[-1]['dataTime']) if rows else 'empty'}",
        "", "## Decisions and validation", "",
        f"- Old/new cutoff: `{args.app_start}` (`{app_start}` Unix seconds). Records before it are old; records at or after it are new.",
        "- Photo-derived points are used only for the old period. New-period photos are omitted because that period is measured by the app.",
        "- Backup points are retained on both sides of the cutoff; their old/new classification is determined from `dataTime`.",
        "- Old/new is not written as an extra CSV column because Footprint requires the exact 11-column import schema.",
        f"- `accuracy` for photo-derived rows: `{args.accuracy:.6f}` meters.",
        f"- Photo-to-photo thinning: `{args.photo_dedup_seconds}` seconds and `{args.photo_dedup_meters:g}` meters; the earliest point in each nearby burst is kept.",
        f"- Duplicate thresholds: `{args.duplicate_seconds}` seconds and `{args.duplicate_meters:g}` meters; configurable with command-line options.",
        "- Backup schema: required to match the verified 11-column format exactly.",
        "- All records were sorted ascending and `distance` was recomputed over the complete merged sequence using the Haversine formula.",
        "- EXIF GPS speed is converted to m/s using `GPSSpeedRef`; absent or unknown speed is `-1.000000`.",
        "", "## Missing timezone offsets requiring review", "",
    ]
    if missing:
        lines.append(f"These rows used the explicit fallback `{args.missing_offset}`. Supply `--timezone-table` and rerun if it is wrong.")
        lines.append("")
        lines.append("| File | Local EXIF timestamp | Coordinates | Fallback |")
        lines.append("|---|---|---|---|")
        for item in missing:
            filename = item["file"].replace("|", "\\|")
            lines.append(f"| {filename} | {item['date']} | {item['latitude']:.6f}, {item['longitude']:.6f} | {item['offset']} |")
    else:
        lines.append("None.")
    lines += [
        "", "## Timezone correction table format", "",
        "Use a CSV with `start,end,offset`, where dates/times are local EXIF wall times. Example:", "",
        "```csv", "start,end,offset", "2018-01-01,2018-12-31,+08:00", "2019-01-01 00:00:00,2019-01-15 23:59:59,+09:00", "```", "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    args = arguments()
    try:
        if (
            args.accuracy < 0 or args.photo_dedup_seconds < 0
            or args.photo_dedup_meters < 0 or args.duplicate_seconds < 0
            or args.duplicate_meters < 0
        ):
            raise ValueError("accuracy and duplicate thresholds must be non-negative")
        parse_offset(args.missing_offset)
        app_start = parse_app_start(args.app_start)
        ranges = load_timezone_table(args.timezone_table)
        backup_rows = load_backup(args.backup)
        old_backup_count = sum(row["dataTime"] < app_start for row in backup_rows)
        if args.photos:
            files = photo_files(args.photos)
            exif_rows = extract_exif(args.photos, len(files))
            total_photos, source_note = len(files), str(args.photos)
        elif args.exif_csv:
            exif_rows = load_exif_csv(args.exif_csv)
            total_photos, source_note = len(exif_rows), str(args.exif_csv)
        else:
            exif_rows, total_photos = [], 0
            source_note = "none supplied (backup-only output)"
        photo_rows, skipped, missing = convert_photos(exif_rows, args.accuracy, ranges, args.missing_offset)
        if total_photos > len(exif_rows):
            skipped["not readable by exiftool"] += total_photos - len(exif_rows)
        old_photo_rows = [row for row in photo_rows if row["dataTime"] < app_start]
        new_photo_count = len(photo_rows) - len(old_photo_rows)
        thinned_photos, photo_duplicate_count = remove_nearby_photo_duplicates(
            old_photo_rows, args.photo_dedup_seconds, args.photo_dedup_meters
        )
        kept_photos, duplicate_count = remove_backup_duplicates(
            thinned_photos, backup_rows, args.duplicate_seconds, args.duplicate_meters
        )
        merged = backup_rows + kept_photos
        recompute_distances(merged)
        write_output(args.output, merged)
        write_report(
            args.report, args, app_start, total_photos, len(photo_rows), skipped, missing,
            new_photo_count, photo_duplicate_count, duplicate_count, len(backup_rows),
            old_backup_count, merged, source_note,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote {len(merged)} records to {args.output} and report to {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
