import csv
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import footprint_reconstruct as rt
import footprint_filter_flights as ffd
import footprint_repair as repair
from footprint_convert import write_output
from datetime import datetime, timezone


class ReconstructionTests(unittest.TestCase):
    def test_walking_date_ranges_use_inclusive_local_dates(self):
        selected = repair.selected_local_dates(
            ["2026-05-11"], ["2026-05-13:2026-05-15"]
        )
        self.assertEqual(selected, {
            "2026-05-11", "2026-05-13", "2026-05-14", "2026-05-15",
        })

    def test_walk_batches_preserve_order_and_cap_intermediates(self):
        points = [
            {"dataTime": index, "latitude": 0.0, "longitude": index / 1000}
            for index in range(30)
        ]
        batches = repair.waypoint_batches("walk", "WALK", points, 10)
        self.assertTrue(all(len(batch["points"]) <= 12 for batch in batches))
        self.assertEqual(batches[0]["points"][0], points[0])
        self.assertEqual(batches[-1]["points"][-1], points[-1])
        for first, second in zip(batches, batches[1:]):
            self.assertIs(first["points"][-1], second["points"][0])

    def test_walk_request_has_no_driving_or_historical_fields(self):
        batch = {
            "mode": "WALK", "points": [
                {"latitude": 1, "longitude": 2},
                {"latitude": 3, "longitude": 4},
                {"latitude": 5, "longitude": 6},
            ],
        }
        body = repair.batch_request_body(batch)
        self.assertEqual(body["travelMode"], "WALK")
        self.assertEqual(len(body["intermediates"]), 1)
        self.assertNotIn("departureTime", body)
        self.assertNotIn("routingPreference", body)

    def test_walk_plausibility_rejects_distance_or_duration_over_two_x(self):
        policy = {
            "max_route_to_straight_ratio": 2.0,
            "max_route_duration_to_photo_gap_ratio": 2.0,
        }
        first = {"dataTime": 0, "latitude": 0.0, "longitude": 0.0}
        second = {"dataTime": 100, "latitude": 0.0, "longitude": .001}
        straight = rt.haversine(0, 0, 0, .001)
        accepted = repair.walk_leg_plausibility(
            first, second, {"distance_meters": straight * 2, "duration": "200s"}, policy
        )
        rejected_distance = repair.walk_leg_plausibility(
            first, second, {"distance_meters": straight * 2.01, "duration": "100s"}, policy
        )
        rejected_duration = repair.walk_leg_plausibility(
            first, second, {"distance_meters": straight, "duration": "201s"}, policy
        )
        self.assertFalse(accepted["implausible"])
        self.assertTrue(rejected_distance["implausible"])
        self.assertTrue(rejected_duration["implausible"])

    def test_walk_batch_response_keeps_separate_leg_geometry(self):
        batch = {
            "mode": "WALK", "points": [
                {"latitude": 38.5, "longitude": -120.2},
                {"latitude": 40.7, "longitude": -120.95},
                {"latitude": 43.252, "longitude": -126.453},
            ],
        }
        encoded = "_p~iF~ps|U_ulLnnqC_mqNvxq`@"
        response = io.StringIO(json.dumps({"routes": [{
            "distanceMeters": 2, "duration": "2s",
            "polyline": {"encodedPolyline": encoded},
            "legs": [
                {"distanceMeters": 1, "duration": "1s", "polyline": {"encodedPolyline": encoded}},
                {"distanceMeters": 1, "duration": "1s", "polyline": {"encodedPolyline": encoded}},
            ],
        }]}))
        with mock.patch.object(repair.urllib.request, "urlopen", return_value=response):
            route = repair.request_batch(batch, "secret")
        self.assertEqual(len(route["legs"]), 2)
        self.assertEqual(route["legs"][0]["geometry"][0], [38.5, -120.2])

    def test_zero_length_singleton_walk_leg_is_retained_but_rejected(self):
        batch = {
            "mode": "WALK", "points": [
                {"dataTime": 0, "latitude": 38.5, "longitude": -120.2},
                {"dataTime": 100, "latitude": 38.5001, "longitude": -120.2001},
            ],
        }
        response = io.StringIO(json.dumps({"routes": [{"legs": [{
            "duration": "0s", "polyline": {"encodedPolyline": "_p~iF~ps|U"},
        }]}]}))
        with mock.patch.object(repair.urllib.request, "urlopen", return_value=response):
            route = repair.request_batch(batch, "secret")
        leg = route["legs"][0]
        self.assertTrue(leg["route_unavailable"])
        result = repair.walk_leg_plausibility(
            batch["points"][0], batch["points"][1], leg,
            {"max_route_to_straight_ratio": 2, "max_route_duration_to_photo_gap_ratio": 2},
        )
        self.assertTrue(result["implausible"])

    def test_partial_walk_batch_excludes_only_implausible_leg(self):
        points = [
            {"dataTime": 0, "latitude": 0.0, "longitude": 0.0, "altitude": 0},
            {"dataTime": 100, "latitude": 0.0, "longitude": .001, "altitude": 0},
            {"dataTime": 200, "latitude": 0.0, "longitude": .002, "altitude": 0},
        ]
        block = {"batches": [{"batch_id": "batch", "mode": "WALK", "points": points}]}
        progress = {"batch_routes": {"batch": {"legs": [
            {"geometry": [[0, 0], [0, .001]], "plausibility": {"implausible": True}},
            {"geometry": [[0, .001], [0, .002]], "plausibility": {"implausible": False}},
        ]}}}
        model = {"density": {"walk": {"seconds": 20, "meters": 50}}, "generated_step_type": 0}
        generated = repair.route_points_for_block(block, progress, model)
        self.assertTrue(generated)
        self.assertTrue(all(100 < row["dataTime"] < 200 for row in generated))

    def test_audit_geojson_does_not_join_across_rejected_walk_leg(self):
        points = [
            {"dataTime": 0, "latitude": 0.0, "longitude": 0.0, "altitude": 0},
            {"dataTime": 100, "latitude": 0.0, "longitude": .001, "altitude": 0},
            {"dataTime": 200, "latitude": 0.0, "longitude": .002, "altitude": 0},
        ]
        block = {"block_id": "walk", "batches": [{"batch_id": "batch", "mode": "WALK", "points": points}]}
        progress = {"batch_routes": {"batch": {"legs": [
            {"geometry": [[0, 0], [0, .001]], "plausibility": {"implausible": True}},
            {"geometry": [[0, .001], [0, .002]], "plausibility": {"implausible": False}},
        ]}}}
        model = {"density": {"walk": {"seconds": 20, "meters": 50}}, "generated_step_type": 0}
        features = repair.block_audit_features(block, progress, model)
        self.assertEqual(features[0]["geometry"]["type"], "MultiPoint")
        self.assertEqual(features[0]["properties"]["kind"], "candidate_gap")
        self.assertEqual(features[1]["geometry"]["type"], "LineString")
        self.assertEqual(features[1]["geometry"]["coordinates"][0], [.001, 0.0])

    def test_audit_geojson_no_route_uses_unconnected_points(self):
        points = [
            {"dataTime": 0, "latitude": 0.0, "longitude": 0.0},
            {"dataTime": 600, "latitude": 0.0, "longitude": .01},
        ]
        block = {"block_id": "transit", "batches": [{
            "batch_id": "missing", "mode": "TRANSIT", "points": points,
        }]}
        features = repair.block_audit_features(block, {"batch_routes": {}}, {})
        self.assertEqual(len(features), 1)
        self.assertEqual(features[0]["geometry"]["type"], "MultiPoint")
        self.assertEqual(features[0]["properties"]["status"], "no_route")
        self.assertNotEqual(features[0]["geometry"]["type"], "LineString")

    def test_audit_geojson_keeps_adjacent_walk_legs_separate(self):
        points = [
            {"dataTime": 0, "latitude": 0.0, "longitude": 0.0, "altitude": 0},
            {"dataTime": 100, "latitude": 0.0, "longitude": .001, "altitude": 0},
            {"dataTime": 200, "latitude": 0.0, "longitude": .002, "altitude": 0},
        ]
        block = {"block_id": "walk", "batches": [{"batch_id": "batch", "mode": "WALK", "points": points}]}
        progress = {"batch_routes": {"batch": {"legs": [
            {"geometry": [[0, 0], [0, .001]], "plausibility": {"implausible": False}},
            {"geometry": [[0, .001], [0, .002]], "plausibility": {"implausible": False}},
        ]}}}
        model = {"density": {"walk": {"seconds": 20, "meters": 50}}, "generated_step_type": 0}
        features = repair.block_audit_features(block, progress, model)
        self.assertEqual([item["geometry"]["type"] for item in features], ["LineString", "LineString"])
        self.assertEqual(features[0]["geometry"]["coordinates"][-1], [.001, 0.0])
        self.assertEqual(features[1]["geometry"]["coordinates"][0], [.001, 0.0])

    def test_strict_photo_dedup_does_not_repeat_broad_legacy_rule(self):
        existing = [{"dataTime": 100, "latitude": 0.0, "longitude": 0.0}]
        candidates = [
            {"dataTime": 101, "latitude": 0.0, "longitude": .00001},
            {"dataTime": 130, "latitude": 0.0, "longitude": .0001},
        ]
        kept = repair.strict_additions(candidates, existing, 1, 3)
        self.assertEqual(kept, [candidates[1]])

    def test_confirmed_drive_block_prevents_auto_walk_candidate(self):
        anchors = [
            {"source": "A.jpg", "local_time": "2026-05-11 10:00:00", "dataTime": 0, "latitude": 0.0, "longitude": 0.0},
            {"source": "B.jpg", "local_time": "2026-05-11 10:10:00", "dataTime": 600, "latitude": 0.0, "longitude": .001},
        ]
        manifest = [{
            "origin_file": "A.jpg", "destination_file": "B.jpg", "local_day": "2026-05-11",
            "action": "skip", "classification": "short",
        }]
        explicit = [{"start": 0, "end": 600, "mode": "DRIVE"}]
        model = {"thresholds_kmh": {"walk_max": 7}}
        policy = {
            "max_gap_seconds": 3600, "max_leg_meters": 2000,
            "min_api_waypoint_separation_meters": 15,
            "min_session_chain_meters": 100, "max_intermediate_waypoints": 10,
        }
        self.assertEqual(
            repair.build_auto_walking_blocks(
                anchors, manifest, {"2026-05-11"}, explicit, model, policy
            ),
            [],
        )

    def test_strict_ground_export_breaks_only_pre_cutoff_long_jumps(self):
        rows = [
            {"dataTime": 1, "latitude": 0.0, "longitude": 0.0, "distance": 0.0, "speed": 1.0, "heading": 1.0},
            {"dataTime": 2, "latitude": 0.0, "longitude": 2.0, "distance": 1.0, "speed": 1.0, "heading": 1.0},
            {"dataTime": 20, "latitude": 0.0, "longitude": 4.0, "distance": 1.0, "speed": 1.0, "heading": 1.0},
        ]
        broken = ffd.break_long_pre_cutoff_jumps(rows, cutoff=10, threshold=100_000)
        self.assertEqual(len(broken), 1)
        self.assertEqual((rows[1]["distance"], rows[1]["speed"], rows[1]["heading"]), (0.0, -1.0, 0.0))
        self.assertEqual(rows[2]["distance"], 1.0)

    def test_benchmark_replacement_is_bounded_and_sorted(self):
        source = [{"dataTime": 1}, {"dataTime": 5}, {"dataTime": 20}]
        benchmark = [{"dataTime": 8, "kind": "benchmark"}, {"dataTime": 6, "kind": "benchmark"}]
        rows, removed, added = ffd.replace_with_benchmark(source, benchmark, 5, 10)
        self.assertEqual([row["dataTime"] for row in rows], [1, 6, 8, 20])
        self.assertEqual((removed, added), (1, 2))

    def test_flight_arrival_break_does_not_recompute_ground_rows(self):
        rows = [
            {"dataTime": 1, "distance": 12.0, "speed": 2.0, "heading": 3.0},
            {"dataTime": 10, "distance": 99.0, "speed": 8.0, "heading": 7.0},
            {"dataTime": 11, "distance": 4.0, "speed": 1.0, "heading": 6.0},
        ]
        marked = ffd.mark_window_arrivals_disconnected(
            rows, [{"segment_id": "flight", "end": 10}]
        )
        self.assertEqual(len(marked), 1)
        self.assertEqual((rows[1]["distance"], rows[1]["speed"], rows[1]["heading"]), (0.0, -1.0, 0.0))
        self.assertEqual((rows[2]["distance"], rows[2]["speed"], rows[2]["heading"]), (4.0, 1.0, 6.0))

    def test_thresholds_are_loaded_from_single_config(self):
        config = rt.load_thresholds(Path("thresholds.json"))
        self.assertEqual(config["fallback"]["transit_to_bicycle_max_meters"], 10000)
        self.assertEqual(config["gps_fix"]["max_auto_retime_seconds"], 300)

    def test_stale_gps_fix_is_retimed_but_extreme_fix_is_quarantined(self):
        self.assertEqual(rt.choose_location_timestamp(1000, 999), (1000, "fresh", 1))
        self.assertEqual(rt.choose_location_timestamp(1000, 900), (900, "stale_retimed", 100))
        self.assertEqual(rt.choose_location_timestamp(1000, 600), (None, "too_stale_review", 400))

    def test_feedback_matches_stable_filenames_and_calibrates_override(self):
        row = {field: "" for field in rt.MANIFEST_FIELDS}
        row.update(
            origin_file="photos/IMG_A.JPG", destination_file="photos/IMG_B.HEIC",
            local_day="2026-01-01", classification="land_route", confidence="high",
            action="pending", proposed_mode="DRIVE",
        )
        feedback = {
            "segment_overrides": [{
                "id": "known_skip", "origin_file": "IMG_A.JPG", "destination_file": "IMG_B.HEIC",
                "local_day": "2026-01-01", "action": "skip", "review_notes": "verified stale fix",
            }],
            "review_outcomes": [],
        }
        reviewed = dict(row)
        self.assertEqual(rt.apply_feedback([reviewed], feedback), ["known_skip"])
        self.assertEqual(reviewed["action"], "skip")
        rt.record_review_outcomes(feedback, [row], [reviewed], {("IMG_A.JPG", "IMG_B.HEIC", "2026-01-01")})
        calibration = rt.confidence_calibration(feedback)
        self.assertEqual(calibration[("land_route", "high")], {"reviewed": 1, "overrides": 1})

    def test_failure_patterns_are_batched_by_region(self):
        row = {field: "" for field in rt.MANIFEST_FIELDS}
        row.update(segment_id="a", origin_country="JP", destination_country="JP")
        groups = rt.grouped_failure_patterns([row], {"attempt_log": [
            {"segment_id": "a", "mode": "TRANSIT", "status": "no_route"},
            {"segment_id": "a", "mode": "TRANSIT", "status": "no_route"},
        ]})
        self.assertEqual(groups[("JP", "TRANSIT", "no_route")]["count"], 2)

    def test_paid_cache_is_rekeyed_by_stable_photo_pair(self):
        old = {field: "" for field in rt.MANIFEST_FIELDS}
        old.update(segment_id="old", local_day="2026-05-11", origin_file="photos/IMG_A.JPG", destination_file="photos/IMG_B.JPG", proposed_mode="DRIVE")
        new = dict(old)
        new.update(segment_id="new", origin_file="photos2026/IMG_A.JPG", destination_file="photos2026/IMG_B.JPG")
        route = {"mode": "DRIVE", "geometry": [[0, 0], [1, 1]]}
        progress = {"routes": {"old": route}}
        reused = rt.reuse_cached_routes_by_photo_pair([new], [old], progress)
        self.assertEqual(reused, [{"old_segment_id": "old", "new_segment_id": "new"}])
        self.assertIs(progress["routes"]["new"], route)

    def test_paid_cache_is_reused_for_unique_matching_endpoints(self):
        old = {field: "" for field in rt.MANIFEST_FIELDS}
        old.update(segment_id="old", local_day="2026-05-11", origin_file="IMG_A.JPG", destination_file="IMG_B.JPG", proposed_mode="DRIVE", origin_latitude="35", origin_longitude="139", destination_latitude="35.1", destination_longitude="139.1")
        new = dict(old)
        new.update(segment_id="new", destination_file="IMG_C.JPG")
        route = {"mode": "DRIVE", "geometry": [[35, 139], [35.1, 139.1]]}
        progress = {"routes": {"old": route}}
        reused = rt.reuse_cached_routes_by_photo_pair([new], [old], progress)
        self.assertEqual(reused[0]["old_segment_id"], "old")

    def test_transit_request_is_explicit_and_well_formed(self):
        row={"origin_latitude":"35.0","origin_longitude":"139.0","destination_latitude":"35.1","destination_longitude":"139.1"}
        now=datetime(2026,8,21,0,0,tzinfo=timezone.utc)
        body=rt.route_request_body(row,"TRANSIT",now)
        self.assertEqual(body["departureTime"],"2026-08-21T00:15:00Z")
        self.assertEqual(body["transitPreferences"]["routingPreference"],"LESS_WALKING")
        self.assertIn("LIGHT_RAIL",body["transitPreferences"]["allowedTravelModes"])
    def test_polyline_decoder(self):
        self.assertEqual(
            rt.decode_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@"),
            [[38.5, -120.2], [40.7, -120.95], [43.252, -126.453]],
        )

    def test_request_route_rejects_and_reports_truncated_polyline(self):
        row = {
            "origin_latitude": "0", "origin_longitude": "0",
            "destination_latitude": "1", "destination_longitude": "1",
            "proposed_mode": "DRIVE",
        }
        response = io.StringIO(json.dumps({
            "routes": [{"distanceMeters": 1, "duration": "1s", "polyline": {"encodedPolyline": "_"}}]
        }))
        with mock.patch.object(rt.urllib.request, "urlopen", return_value=response):
            with self.assertRaisesRegex(rt.RouteDecodeError, "truncated encoded polyline") as caught:
                rt.request_route(row, "secret")
        self.assertEqual(caught.exception.encoded_length, 1)
        self.assertIn("routes", caught.exception.response_body)

    def test_slerp_endpoints_and_midpoint(self):
        self.assertEqual(rt.slerp(0, 0, 0, 90, 0), (0.0, 0.0))
        self.assertAlmostEqual(rt.slerp(0, 0, 0, 90, 0.5)[1], 45.0, places=6)
        self.assertAlmostEqual(rt.slerp(0, 0, 0, 90, 1)[1], 90.0, places=6)

    def test_long_haul_slerp_curves_and_splits_distance_evenly(self):
        origin = (22.3, 114.2)
        destination = (37.6, -122.4)
        midpoint = rt.slerp(*origin, *destination, .5)
        linear_latitude = (origin[0] + destination[0]) / 2
        self.assertGreater(abs(midpoint[0] - linear_latitude), 10)
        first_half = rt.haversine(*origin, *midpoint)
        second_half = rt.haversine(*midpoint, *destination)
        self.assertAlmostEqual(first_half, second_half, delta=1)

    def test_flight_density_uses_cruise_spacing_and_bounds(self):
        first = {"dataTime": 0, "latitude": 0, "longitude": 0, "altitude": 0}
        second = {"dataTime": 50000, "latitude": 0, "longitude": 90, "altitude": 0}
        intervals = rt.flight_interval_count(first, second)
        expected = round(rt.haversine(0, 0, 0, 90) / rt.FLIGHT_SPACING_METERS)
        self.assertLessEqual(abs(intervals - expected), 1)
        self.assertEqual(len(rt.generated_flight_points(first, second, 0)), intervals - 1)
        self.assertLessEqual(intervals, rt.FLIGHT_MAX_INTERVALS)

    def test_gcj_exact_inverse_round_trip_and_bounds(self):
        # Synthetic mainland-China coordinate; never use a private photo anchor
        # in the public regression suite.
        wgs = (30.0, 120.0)
        gcj = rt.wgs84_to_gcj02(*wgs)
        restored = rt.gcj02_to_wgs84_exact(*gcj)
        self.assertLess(rt.haversine(*wgs, *restored), .5)
        self.assertEqual(rt.gcj02_to_wgs84_exact(35.0, 139.0), (35.0, 139.0))

    def test_gcj_conversion_requires_clear_dataset_level_improvement(self):
        already_wgs = [{"raw_endpoint_m": (5, 20), "hypothetical_endpoint_m": (400, 450)}]
        shifted_gcj = [{"raw_endpoint_m": (400, 450), "hypothetical_endpoint_m": (5, 20)}]
        ambiguous = [{"raw_endpoint_m": (100, 120), "hypothetical_endpoint_m": (80, 90)}]
        self.assertFalse(rt.should_apply_gcj_inverse(already_wgs))
        self.assertTrue(rt.should_apply_gcj_inverse(shifted_gcj))
        self.assertFalse(rt.should_apply_gcj_inverse(ambiguous))

    def test_gcj_route_conversion_preserves_pass_through_endpoints(self):
        geometry = [[30.0, 120.0], [30.1, 120.1], [30.2, 120.2]]
        converted = rt.gcj_route_interior_to_wgs84(geometry)
        self.assertEqual(converted[0], geometry[0])
        self.assertEqual(converted[-1], geometry[-1])
        self.assertNotEqual(converted[1], geometry[1])

    def test_generated_points_stay_between_anchors(self):
        first = {"dataTime": 1000, "latitude": 0, "longitude": 0, "altitude": 10}
        second = {"dataTime": 1100, "latitude": 0, "longitude": .01, "altitude": 20}
        rows = rt.generated_points(first, second, [[0, 0], [0, .01]], {"seconds": 20, "meters": 500}, 0)
        self.assertTrue(rows)
        self.assertTrue(all(1000 < row["dataTime"] < 1100 for row in rows))
        self.assertEqual([row["dataTime"] for row in rows], sorted(row["dataTime"] for row in rows))

    def test_same_timestamp_nearby_photos_are_skipped(self):
        first = {"dataTime": 100, "latitude": 0, "longitude": 0, "country": "CN"}
        second = {"dataTime": 100, "latitude": 0, "longitude": .0001, "country": "CN"}
        model = {"thresholds_kmh": {"walk_max": 7, "cycle_max": 25, "flight_min": 150}}
        result = rt.classify(first, second, model)
        self.assertEqual(result[4:6], ("duplicate_timestamp", "skip"))

    def test_long_fast_international_gap_is_flight(self):
        first = {"dataTime": 0, "latitude": 0, "longitude": 0, "country": "CN"}
        second = {"dataTime": 36000, "latitude": 0, "longitude": 20, "country": "US"}
        model = {"thresholds_kmh": {"walk_max": 7, "cycle_max": 25, "flight_min": 200}}
        with mock.patch.object(rt, "ocean_fraction", return_value=.5):
            result = rt.classify(first, second, model)
        self.assertEqual(result[4:6], ("flight", "pending"))

    def test_walking_speed_over_two_km_is_reviewed_for_hidden_drive_dwell(self):
        first = {"dataTime": 0, "latitude": 0, "longitude": 0, "country": "CA"}
        second = {"dataTime": 2760, "latitude": .02, "longitude": 0, "country": "CA"}
        model = {"thresholds_kmh": {"walk_max": 7, "cycle_max": 25, "flight_min": 150}}
        result = rt.classify(first, second, model)
        self.assertEqual(result[4:6], ("possible_drive_with_dwell", "pending"))
        self.assertEqual(result[7], "DRIVE")

    def test_manifest_validation_rejects_approved_route_without_mode(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "review.csv"
            row = {field: "" for field in rt.MANIFEST_FIELDS}
            row.update(segment_id="abc", action="approve_route")
            rt.write_manifest(path, [row])
            with self.assertRaisesRegex(ValueError, "approved route needs"):
                rt.read_manifest(path)

    def test_fetch_pauses_at_eighty_percent_and_persists(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = root / "review.csv"
            progress = root / "progress.json"
            report = root / "report.md"
            state = root / "state.json"
            state.write_text('{"timezone_conflicts": []}')
            rows = []
            for index in range(10):
                row = {field: "" for field in rt.MANIFEST_FIELDS}
                row.update(
                    segment_id=str(index), action="approve_route", proposed_mode="DRIVE",
                    origin_latitude="0", origin_longitude="0",
                    destination_latitude="0", destination_longitude="1",
                )
                rows.append(row)
            rt.write_manifest(manifest, rows)
            args = type("Args", (), {
                "max_api_calls": 10, "manifest": manifest, "progress": progress,
                "report": report, "state": state, "acknowledge_80_percent": False,
            })()
            fake = {"mode": "DRIVE", "distance_meters": 1, "duration": "1s", "geometry": [[0, 0], [0, 1]]}
            with mock.patch.dict(os.environ, {"GOOGLE_ROUTES_API_KEY": "secret"}), mock.patch.object(rt, "request_route", return_value=fake) as request:
                self.assertEqual(rt.fetch(args), 75)
            self.assertEqual(request.call_count, 8)
            saved = json.loads(progress.read_text())
            self.assertEqual(len(saved["routes"]), 8)
            self.assertEqual(saved["api_calls_total"], 8)
            self.assertIn("paused at 80%", report.read_text())

    def test_fetch_eighty_percent_checkpoint_rounds_up_for_odd_limit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); manifest = root / "review.csv"; progress = root / "progress.json"
            report = root / "report.md"; state = root / "state.json"
            state.write_text('{"timezone_conflicts": []}')
            rows = []
            for index in range(11):
                row = {field: "" for field in rt.MANIFEST_FIELDS}
                row.update(segment_id=str(index), action="approve_route", proposed_mode="DRIVE",
                           origin_latitude="0", origin_longitude="0", destination_latitude="0", destination_longitude="1")
                rows.append(row)
            rt.write_manifest(manifest, rows)
            args = type("Args", (), {"max_api_calls": 11, "manifest": manifest, "progress": progress,
                                      "report": report, "state": state, "acknowledge_80_percent": False})()
            fake = {"mode": "DRIVE", "distance_meters": 1, "duration": "1s", "geometry": [[0, 0], [0, 1]]}
            with mock.patch.dict(os.environ, {"GOOGLE_ROUTES_API_KEY": "secret"}), mock.patch.object(rt, "request_route", return_value=fake) as request:
                self.assertEqual(rt.fetch(args), 75)
            self.assertEqual(request.call_count, 9)
            self.assertEqual(json.loads(progress.read_text())["api_calls_total"], 9)

    def test_fetch_hard_limit_preserves_partial_progress(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = root / "review.csv"; progress = root / "progress.json"
            report = root / "report.md"; state = root / "state.json"
            state.write_text('{"timezone_conflicts": []}')
            rows=[]
            for index in range(4):
                row={field:"" for field in rt.MANIFEST_FIELDS}
                row.update(segment_id=str(index),action="approve_route",proposed_mode="DRIVE",origin_latitude="0",origin_longitude="0",destination_latitude="0",destination_longitude="1")
                rows.append(row)
            rt.write_manifest(manifest,rows)
            args=type("Args",(),{"max_api_calls":2,"manifest":manifest,"progress":progress,"report":report,"state":state,"acknowledge_80_percent":True})()
            fake={"mode":"DRIVE","distance_meters":1,"duration":"1s","geometry":[[0,0],[0,1]]}
            with mock.patch.dict(os.environ,{"GOOGLE_ROUTES_API_KEY":"secret"}),mock.patch.object(rt,"request_route",return_value=fake) as request:
                self.assertEqual(rt.fetch(args),76)
            self.assertEqual(request.call_count,2)
            saved=json.loads(progress.read_text())
            self.assertEqual(len(saved["routes"]),2)
            self.assertEqual(saved["api_calls_total"],2)
            self.assertIn("hard call limit reached",report.read_text())

    def test_short_transit_no_route_retries_bicycle(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);manifest=root/"review.csv";state=root/"state.json";progress=root/"progress.json";report=root/"report.md"
            state.write_text('{"timezone_conflicts": []}')
            row={field:"" for field in rt.MANIFEST_FIELDS}
            row.update(segment_id="short",action="approve_route",proposed_mode="TRANSIT",distance_meters="9500",gap_seconds="10",origin_latitude="0",origin_longitude="0",destination_latitude="0",destination_longitude="1")
            rt.write_manifest(manifest,[row])
            args=type("Args",(),{"max_api_calls":10,"manifest":manifest,"progress":progress,"report":report,"state":state,"acknowledge_80_percent":False})()
            bicycle={"mode":"BICYCLE","distance_meters":1,"duration":"1s","geometry":[[0,0],[0,1]]}
            with mock.patch.dict(os.environ,{"GOOGLE_ROUTES_API_KEY":"secret"}),mock.patch.object(rt,"request_route",side_effect=[rt.NoRouteError("none"),bicycle]) as request:
                self.assertEqual(rt.fetch(args),0)
            saved=json.loads(progress.read_text())
            self.assertEqual(request.call_count,2)
            self.assertEqual(saved["api_calls_total"],2)
            self.assertEqual(saved["routes"]["short"]["mode"],"BICYCLE")
            self.assertEqual(saved["routes"]["short"]["reviewed_mode"],"TRANSIT")
            self.assertNotIn("short", saved["skipped_implausible_fallback"])

    def test_transit_above_ten_km_does_not_automatically_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); manifest = root / "review.csv"; state = root / "state.json"
            progress = root / "progress.json"; report = root / "report.md"
            state.write_text('{"timezone_conflicts": []}')
            row = {field: "" for field in rt.MANIFEST_FIELDS}
            row.update(segment_id="long", action="approve_route", proposed_mode="TRANSIT",
                       distance_meters="10001", origin_latitude="0", origin_longitude="0",
                       destination_latitude="0", destination_longitude="1")
            rt.write_manifest(manifest, [row])
            args = type("Args", (), {"max_api_calls": 10, "manifest": manifest, "progress": progress,
                                      "report": report, "state": state, "acknowledge_80_percent": False})()
            with mock.patch.dict(os.environ, {"GOOGLE_ROUTES_API_KEY": "secret"}), mock.patch.object(
                rt, "request_route", side_effect=rt.NoRouteError("none")
            ) as request:
                with self.assertRaises(rt.NoRouteError):
                    rt.fetch(args)
            self.assertEqual(request.call_count, 1)
            saved = json.loads(progress.read_text())
            self.assertEqual(saved["attempt_log"][0]["mode"], "TRANSIT")
            self.assertNotIn("long", saved["pending_fallback"])

    def test_implausible_bicycle_fallback_uses_distance_or_duration_guard(self):
        row = {"distance_meters": "1000", "gap_seconds": "100"}
        distance_detour = {"distance_meters": 2001, "duration": "100s"}
        duration_detour = {"distance_meters": 1000, "duration": "201s"}
        boundary = {"distance_meters": 2000, "duration": "200s"}
        self.assertTrue(rt.bicycle_fallback_plausibility(row, distance_detour)["implausible"])
        self.assertTrue(rt.bicycle_fallback_plausibility(row, duration_detour)["implausible"])
        self.assertFalse(rt.bicycle_fallback_plausibility(row, boundary)["implausible"])

    def test_short_transit_double_no_route_logs_and_continues(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);manifest=root/"review.csv";state=root/"state.json";progress=root/"progress.json";report=root/"report.md"
            state.write_text('{"timezone_conflicts": []}')
            row={field:"" for field in rt.MANIFEST_FIELDS}
            row.update(segment_id="short",action="approve_route",proposed_mode="TRANSIT",distance_meters="4000",origin_latitude="0",origin_longitude="0",destination_latitude="0",destination_longitude="1")
            rt.write_manifest(manifest,[row])
            args=type("Args",(),{"max_api_calls":10,"manifest":manifest,"progress":progress,"report":report,"state":state,"acknowledge_80_percent":False})()
            with mock.patch.dict(os.environ,{"GOOGLE_ROUTES_API_KEY":"secret"}),mock.patch.object(rt,"request_route",side_effect=[rt.NoRouteError("none"),rt.NoRouteError("none")]) as request:
                self.assertEqual(rt.fetch(args),0)
            saved=json.loads(progress.read_text())
            self.assertEqual(request.call_count,2)
            self.assertIn("short",saved["skipped_no_route"])
            self.assertNotIn("short",saved["routes"])

    def test_finalize_writes_valid_sorted_csv(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder); backup=root/"backup.csv"; output=root/"out.csv"
            base={"dataTime":200,"locType":1,"longitude":1.0,"latitude":0.0,"heading":0.0,"accuracy":5.0,"speed":0.0,"distance":0.0,"isBackForeground":1,"stepType":0,"altitude":0.0}
            write_output(backup,[base])
            anchor=dict(base); anchor.update(dataTime=100,longitude=0.0,source="photo",local_time="1970-01-01 00:01:40",timezone="UTC",timezone_conflict=False,country="XX")
            state=root/"state.json"; state.write_text(json.dumps({"timezone_conflicts":[],"anchors":[anchor],"model":{"density":{},"generated_step_type":0}}))
            manifest=root/"review.csv"; rt.write_manifest(manifest,[])
            args=type("Args",(),{"manifest":manifest,"state":state,"progress":root/"none.json","backup":backup,"output":output,"report":root/"final.md","duplicate_seconds":10,"duplicate_meters":10})()
            rt.finalize(args)
            with output.open(newline="") as handle: rows=list(csv.DictReader(handle))
            self.assertEqual([int(row["dataTime"]) for row in rows],[100,200])
            self.assertEqual(list(rows[0]),rt.FIELDS)

    def test_fetch_missing_key_makes_no_call(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state = root / "state.json"; state.write_text('{"timezone_conflicts": []}')
            manifest = root / "review.csv"; rt.write_manifest(manifest, [])
            args = type("Args", (), {"max_api_calls": 1, "state": state, "manifest": manifest})()
            with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(rt, "request_route") as request:
                with self.assertRaisesRegex(RuntimeError, "GOOGLE_ROUTES_API_KEY"):
                    rt.fetch(args)
                request.assert_not_called()

    def test_fetch_timezone_conflict_blocks_before_api(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state = root / "state.json"; state.write_text('{"timezone_conflicts": [{"file":"x"}]}')
            args = type("Args", (), {"max_api_calls": 1, "state": state})()
            with mock.patch.dict(os.environ, {"GOOGLE_ROUTES_API_KEY": "secret"}), mock.patch.object(rt, "request_route") as request:
                with self.assertRaisesRegex(ValueError, "timezone conflicts"):
                    rt.fetch(args)
                request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
