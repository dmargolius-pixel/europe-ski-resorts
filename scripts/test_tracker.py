"""Unit tests for the refactored ski weather tracker pipeline."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import fetch_all_trackers
from build_climatology import compute_resort_climatology_from_daily
from payload_builders import build_extended_payload, build_personal_payloads, build_public_payloads
from snowpack_model import (
    apply_base_tier_nwp_guard,
    extract_tier_metrics,
    find_current_hour_end_idx,
    resolve_raw_snow_depth_cm,
    simulate_piste_snowpack,
)
from sync_extended_resorts import build_extended_catalogue
from tracker_lib import (
    compute_snow_anomaly_pct,
    deduplicate_resorts,
    is_already_updated_today,
    lookup_climatology_baseline,
    needs_bootstrap,
    resolve_resort_geometry,
    validate_tracker_results,
)


def _hourly_series(start_iso: str, hours: int) -> list[str]:
    start = datetime.fromisoformat(start_iso)
    return [(start + timedelta(hours=i)).strftime("%Y-%m-%dT%H:00") for i in range(hours)]


class TrackerPipelineTests(unittest.TestCase):
    def test_deduplicate_resorts_removes_overlap_across_all_three_lists(self) -> None:
        pub = [{"id": "meribel", "name": "Méribel"}, {"id": "zermatt", "name": "Zermatt"}]
        pers = [{"id": "meribel", "name": "Méribel"}, {"id": "tignes", "name": "Tignes"}]
        ext = [
            {
                "slug": "meribel", "tracker_id": "meribel", "name": "Méribel", "country": "France",
                "latitude": 45.39, "longitude": 6.56, "base_elevation": 1450, "peak_elevation": 2952,
            },
            {
                "slug": "alpe-dhuez", "tracker_id": "alpe-dhuez", "name": "Alpe d'Huez", "country": "France",
                "latitude": 45.09, "longitude": 6.07, "base_elevation": 1100, "peak_elevation": 3330,
            },
        ]
        unique = deduplicate_resorts(pub, pers, ext)
        self.assertEqual([r["id"] for r in unique], ["meribel", "zermatt", "tignes", "alpe-dhuez"])

    def test_needs_bootstrap_uses_past_days_8_when_state_is_fresh(self) -> None:
        now = datetime(2026, 12, 1, 5, 15, tzinfo=timezone.utc)
        fresh = {
            t: {"season": "2026-2027", "last_hour": "2026-11-30T06:00", "pack_cm": 50.0}
            for t in ("base", "mid", "peak")
        }
        stale = {
            t: {"season": "2026-2027", "last_hour": "2026-11-20T06:00", "pack_cm": 50.0}
            for t in ("base", "mid", "peak")
        }
        self.assertFalse(needs_bootstrap(fresh, "2026-2027", now))
        self.assertTrue(needs_bootstrap(stale, "2026-2027", now))
        self.assertTrue(needs_bootstrap(None, "2026-2027", now))

    def test_find_current_hour_end_idx_includes_overnight_snow(self) -> None:
        times = _hourly_series("2026-11-27T00:00", 48)
        now_utc = datetime(2026, 11, 28, 5, 15, tzinfo=timezone.utc)
        end_idx = find_current_hour_end_idx(times, utc_offset_seconds=3600, now_utc=now_utc)
        self.assertEqual(end_idx, 31)
        self.assertEqual(times[end_idx - 1], "2026-11-28T06:00")

    def test_glacier_depot_anchored_to_15_october_not_sliding_21_days(self) -> None:
        times = _hourly_series("2026-10-01T00:00", 40 * 24)
        snow = [0.0] * len(times)
        temps = [5.0 if i < 14 * 24 else -4.0 for i in range(len(times))]

        pack_after, state_after = simulate_piste_snowpack(
            times, snow, temps, elev_m=2939, end_idx=35 * 24, is_glacier_sector=True,
            now_utc=datetime(2026, 11, 5, 5, 0, tzinfo=timezone.utc),
        )
        assert state_after is not None
        self.assertTrue(state_after["depot_applied"])
        self.assertGreaterEqual(pack_after, 62.0)

        feb_times = _hourly_series("2027-01-15T00:00", 30 * 24)
        feb_snow = [0.0] * len(feb_times)
        feb_temps = [-5.0] * len(feb_times)
        prior_jan = {
            "season": "2026-2027",
            "last_hour": feb_times[0],
            "pack_cm": 195.0,
            "depot_applied": True,
            "nwp_glacier_floor_cm": 0.0,
        }
        feb_pack, feb_state = simulate_piste_snowpack(
            feb_times, feb_snow, feb_temps, elev_m=2939, end_idx=len(feb_times),
            is_glacier_sector=True, prior_state=prior_jan,
            now_utc=datetime(2027, 2, 14, 5, 0, tzinfo=timezone.utc),
        )
        assert feb_state is not None
        self.assertGreater(feb_pack, 160.0)
        self.assertEqual(feb_state["season"], "2026-2027")

    def test_cumulative_snowpack_carries_november_snow_into_february(self) -> None:
        jan_feb_times = _hourly_series("2027-01-10T00:00", 25 * 24)
        snow = [0.0] * len(jan_feb_times)
        temps = [-6.0] * len(jan_feb_times)
        prior = {
            "season": "2026-2027",
            "last_hour": "2027-01-15T06:00",
            "pack_cm": 140.0,
            "depot_applied": False,
            "nwp_glacier_floor_cm": 0.0,
        }
        pack, state = simulate_piste_snowpack(
            jan_feb_times, snow, temps, elev_m=2100, end_idx=len(jan_feb_times),
            is_glacier_sector=False, prior_state=prior,
            now_utc=datetime(2027, 2, 4, 5, 0, tzinfo=timezone.utc),
        )
        assert state is not None
        self.assertGreater(pack, 120.0)
        self.assertEqual(state["last_hour"], jan_feb_times[-1])

    def test_resolve_raw_snow_depth_preserves_winter_250cm_and_catches_dec_bootstrap_glacier(self) -> None:
        feb_now = datetime(2027, 2, 20, 5, 15, tzinfo=timezone.utc)
        dec_now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)

        winter_series = [0.5 + (i * 0.01) for i in range(246)]
        raw_cm, floor = resolve_raw_snow_depth_cm(winter_series, modelled_depth_cm=240.0, now_utc=feb_now)
        self.assertEqual(raw_cm, 295.0)
        self.assertEqual(floor, 0.0)

        # December 60-day bootstrap starting in Oct detects permanent 320 cm NWP glacier mask.
        dec_bootstrap_glacier = [3.20] * (24 * 35) + [3.65] * 24
        adj_cm, detected_floor = resolve_raw_snow_depth_cm(
            dec_bootstrap_glacier,
            modelled_depth_cm=55.0,
            now_utc=dec_now,
            window_start_iso="2026-10-02T00:00",
        )
        self.assertEqual(detected_floor, 320.0)
        self.assertEqual(adj_cm, 45.0)

    def test_climatology_handles_new_year_wrap_and_leap_day(self) -> None:
        start = date(2019, 12, 25)
        end = date(2022, 12, 31)
        times: list[str] = []
        snow: list[float] = []
        depth: list[float] = []
        cur = start
        while cur <= end:
            times.append(cur.isoformat())
            snow.append(5.0 if cur.month in (12, 1, 2) else 0.0)
            depth.append(0.80 if cur.month in (12, 1, 2) else 0.0)
            cur += timedelta(days=1)

        clim_resort = compute_resort_climatology_from_daily(times, snow, depth, start_year=2020, end_year=2022)
        self.assertEqual(clim_resort["days"]["01-02"], [35.0, 80.0])
        self.assertIn("02-29", clim_resort["days"])

        clim_doc = {"resorts": {"test-resort": clim_resort}}
        b_snow, b_depth, _, has_clim = lookup_climatology_baseline(clim_doc, "test-resort", date(2027, 1, 2))
        self.assertEqual((b_snow, b_depth, has_clim), (35.0, 80.0, True))

    def test_validation_blocks_zeroed_winter_baselines_only_when_required(self) -> None:
        rows = [
            {
                "id": "alpe-dhuez",
                "snow_depth_cm": 110.0,
                "snow_depth_base_cm": 20.0,
                "snow_depth_peak_cm": 180.0,
                "current_snowfall_cm": 40.0,
                "snowfall_base_cm": 10.0,
                "snowfall_peak_cm": 55.0,
                "snowfall_3d_cm": 12.0,
                "snowfall_3d_base_cm": 3.0,
                "snowfall_3d_peak_cm": 18.0,
                "baseline_snowfall_cm": 0.0,
                "baseline_snow_depth_cm": 0.0,
            }
        ]
        pub_errors = validate_tracker_results(rows, 1, 0, date(2026, 12, 1), "public-tracker", require_baselines=True)
        ext_errors = validate_tracker_results(rows, 1, 0, date(2026, 12, 1), "all-resorts-snow", require_baselines=False)
        self.assertTrue(any("collapsed to 0.0" in e for e in pub_errors))
        self.assertEqual(ext_errors, [])

    def test_extract_tier_metrics_counts_overnight_dump(self) -> None:
        times = _hourly_series("2026-11-27T00:00", 48)
        snow = [0.0] * 48
        for idx in range(25, 30):
            snow[idx] = 4.0
        hourly = {
            "time": times,
            "snowfall": snow,
            "precipitation": snow,
            "freezing_level_height": [1500.0] * 48,
            "snow_depth": [0.20] * 48,
            "temperature_2m": [-3.0] * 48,
        }
        metrics, _ = extract_tier_metrics(
            hourly,
            elev_m=2200,
            utc_offset_seconds=3600,
            now_utc=datetime(2026, 11, 28, 5, 15, tzinfo=timezone.utc),
        )
        self.assertEqual(round(metrics["snow_cm"], 1), 20.0)
        self.assertEqual(round(metrics["snow_3d_cm"], 1), 20.0)
        self.assertGreaterEqual(metrics["depth_cm"], 20.0)
        self.assertEqual(compute_snow_anomaly_pct(20.0, 10.0), 100.0)

    def test_extract_tier_metrics_72h_slice_partial_day_boundaries_and_nulls(self) -> None:
        times = _hourly_series("2026-12-12T00:00", 9 * 24)
        snow: list[float | None] = [0.0] * len(times)
        # now_utc=2026-12-20T05:15Z, utc_offset=+3600 -> local 06:15 -> end_idx=199 (times[198]=2026-12-20T06:00)
        # 7d window: [31:199], 3d window: [127:199] (times[127]=2026-12-17T07:00)
        snow[30] = 50.0   # 169h back: outside 7d and 3d
        snow[50] = 10.0   # inside 7d, outside 3d
        snow[126] = 7.0   # 73rd hour back: inside 7d, excluded from 3d
        snow[127] = 3.5   # 72nd hour back: included in 3d
        snow[150] = None  # null hour inside 3d: safely treated as 0.0
        snow[198] = 2.2   # partial current day latest completed hour: included in 3d
        snow[199] = 25.0  # future forecast hour: excluded from both

        hourly = {
            "time": times,
            "snowfall": snow,
            "precipitation": [0.0] * len(times),
            "freezing_level_height": [1500.0] * len(times),
            "snow_depth": [0.50] * len(times),
            "temperature_2m": [-4.0] * len(times),
        }
        metrics, _ = extract_tier_metrics(
            hourly,
            elev_m=2200,
            utc_offset_seconds=3600,
            now_utc=datetime(2026, 12, 20, 5, 15, tzinfo=timezone.utc),
        )
        self.assertEqual(round(metrics["snow_3d_cm"], 1), 5.7)
        self.assertEqual(round(metrics["snow_cm"], 1), 22.7)
        self.assertLessEqual(metrics["snow_3d_cm"], metrics["snow_cm"])

    def test_extract_tier_metrics_72h_timezone_offsets_and_zero_or_missing_snow(self) -> None:
        times = _hourly_series("2026-12-12T00:00", 9 * 24)
        now_utc = datetime(2026, 12, 20, 5, 15, tzinfo=timezone.utc)

        # For UTC+2 (+7200): local 07:15 -> end_idx=200, start_3d=128 (times[128]=2026-12-17T08:00).
        # For UTC-1 (-3600): local 04:15 -> end_idx=197, start_3d=125 (times[125]=2026-12-17T05:00).
        snow_tz: list[float | None] = [0.0] * len(times)
        snow_tz[127] = 4.0  # in UTC-1 3d window, outside UTC+2 3d window
        snow_tz[199] = 6.0  # in UTC+2 3d window (07:00), future in UTC-1
        hourly_tz = {
            "time": times,
            "snowfall": snow_tz,
            "precipitation": [0.0] * len(times),
            "freezing_level_height": [1400.0] * len(times),
            "snow_depth": [0.40] * len(times),
            "temperature_2m": [-3.0] * len(times),
        }
        m_plus2, _ = extract_tier_metrics(hourly_tz, elev_m=2000, utc_offset_seconds=7200, now_utc=now_utc)
        m_minus1, _ = extract_tier_metrics(hourly_tz, elev_m=2000, utc_offset_seconds=-3600, now_utc=now_utc)
        self.assertEqual(round(m_plus2["snow_3d_cm"], 1), 6.0)
        self.assertEqual(round(m_plus2["snow_cm"], 1), 10.0)
        self.assertEqual(round(m_minus1["snow_3d_cm"], 1), 4.0)
        self.assertEqual(round(m_minus1["snow_cm"], 1), 4.0)

        # Zero snow in the last 72h with earlier 7-day snowfall present.
        snow_zero_recent = [0.0] * len(times)
        snow_zero_recent[80] = 18.0
        m_zero, _ = extract_tier_metrics(
            {**hourly_tz, "snowfall": snow_zero_recent},
            elev_m=2000,
            utc_offset_seconds=3600,
            now_utc=now_utc,
        )
        self.assertEqual(m_zero["snow_3d_cm"], 0.0)
        self.assertEqual(round(m_zero["snow_cm"], 1), 18.0)

        # Missing snowfall key and all-None array safely return 0.0.
        m_missing, _ = extract_tier_metrics(
            {"time": times},
            elev_m=2000,
            utc_offset_seconds=3600,
            now_utc=now_utc,
        )
        m_nulls, _ = extract_tier_metrics(
            {"time": times, "snowfall": [None] * len(times)},
            elev_m=2000,
            utc_offset_seconds=3600,
            now_utc=now_utc,
        )
        self.assertEqual(m_missing["snow_3d_cm"], 0.0)
        self.assertEqual(m_nulls["snow_3d_cm"], 0.0)

    def test_compute_resort_metrics_emits_3d_tiers_and_fallbacks(self) -> None:
        geom = resolve_resort_geometry({
            "id": "meribel",
            "name": "Méribel",
            "latitude": 45.39,
            "longitude": 6.56,
            "base_elevation": 1450,
            "peak_elevation": 2952,
        })
        now_utc = datetime(2026, 12, 20, 5, 15, tzinfo=timezone.utc)
        times = _hourly_series("2026-12-12T00:00", 9 * 24)

        def _make_resp(older_cm: float, recent_cm: float) -> dict[str, object]:
            snow = [0.0] * len(times)
            snow[80] = older_cm
            snow[190] = recent_cm
            return {
                "utc_offset_seconds": 3600,
                "hourly": {
                    "time": times,
                    "snowfall": snow,
                    "precipitation": snow,
                    "freezing_level_height": [1500.0] * len(times),
                    "snow_depth": [0.60] * len(times),
                    "temperature_2m": [-4.0] * len(times),
                },
            }

        triplet = (_make_resp(5.0, 2.34), _make_resp(12.0, 8.66), _make_resp(20.0, 15.14))
        metrics, _, failed = fetch_all_trackers.compute_resort_metrics(
            geom=geom,
            triplet=triplet,
            climatology=None,
            resort_state={},
            previous_resort_data=None,
            now_utc=now_utc,
        )
        self.assertFalse(failed)
        self.assertEqual(metrics["snowfall_3d_base_cm"], 2.3)
        self.assertEqual(metrics["snowfall_3d_cm"], 8.7)
        self.assertEqual(metrics["snowfall_3d_peak_cm"], 15.1)
        self.assertLessEqual(metrics["snowfall_3d_cm"], metrics["current_snowfall_cm"])

        # Fallback carries forward prior snowfall_3d_* values when present.
        prev_with_3d = {
            "current_snowfall_cm": 20.7,
            "snowfall_base_cm": 7.3,
            "snowfall_peak_cm": 35.1,
            "snowfall_3d_cm": 8.7,
            "snowfall_3d_base_cm": 2.3,
            "snowfall_3d_peak_cm": 15.1,
            "snow_depth_cm": 80.0,
            "snow_depth_base_cm": 30.0,
            "snow_depth_peak_cm": 120.0,
        }
        fb_metrics, _, fb_failed = fetch_all_trackers.compute_resort_metrics(
            geom=geom, triplet=None, climatology=None, resort_state={}, previous_resort_data=prev_with_3d, now_utc=now_utc
        )
        self.assertTrue(fb_failed)
        self.assertEqual(fb_metrics["snowfall_3d_cm"], 8.7)
        self.assertEqual(fb_metrics["snowfall_3d_base_cm"], 2.3)
        self.assertEqual(fb_metrics["snowfall_3d_peak_cm"], 15.1)

        # Fallback defaults absent prior snowfall_3d_* fields cleanly to 0.0.
        prev_legacy = {"current_snowfall_cm": 14.0, "snowfall_base_cm": 5.0, "snowfall_peak_cm": 22.0}
        fb_legacy, _, _ = fetch_all_trackers.compute_resort_metrics(
            geom=geom, triplet=None, climatology=None, resort_state={}, previous_resort_data=prev_legacy, now_utc=now_utc
        )
        self.assertEqual(fb_legacy["snowfall_3d_cm"], 0.0)
        self.assertEqual(fb_legacy["snowfall_3d_base_cm"], 0.0)
        self.assertEqual(fb_legacy["snowfall_3d_peak_cm"], 0.0)

        # Fallback with no previous data emits 0.0 across all 3d tiers.
        fb_empty, _, _ = fetch_all_trackers.compute_resort_metrics(
            geom=geom, triplet=None, climatology=None, resort_state={}, previous_resort_data=None, now_utc=now_utc
        )
        self.assertEqual(fb_empty["snowfall_3d_cm"], 0.0)
        self.assertEqual(fb_empty["snowfall_3d_base_cm"], 0.0)
        self.assertEqual(fb_empty["snowfall_3d_peak_cm"], 0.0)

    def test_is_already_updated_today_checks_both_public_and_extended(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pub = Path(tmp) / "public.json"
            ext = Path(tmp) / "ext.json"
            pub.write_text(
                json.dumps({
                    "last_updated": "2026-12-01T05:16:00+00:00",
                    "resorts": [{"id": "chamonix", "baseline_snow_depth_cm": 71.0, "baseline_snowfall_cm": 27.0}],
                }),
                encoding="utf-8",
            )
            # Missing extended file returns False when extended path is required.
            self.assertFalse(is_already_updated_today(str(pub), date(2026, 12, 1), str(ext)))
            ext.write_text(
                json.dumps({"last_updated": "2026-12-01T05:16:00+00:00", "resorts": {"chamonix": {}}}),
                encoding="utf-8",
            )
            self.assertTrue(is_already_updated_today(str(pub), date(2026, 12, 1), str(ext)))

    def test_fetch_forecasts_batched_falls_back_per_resort_on_batch_error(self) -> None:
        geoms = [
            resolve_resort_geometry({
                "id": "meribel", "name": "Méribel", "latitude": 45.39, "longitude": 6.56,
                "base_elevation": 1450, "peak_elevation": 2952,
            }),
            resolve_resort_geometry({
                "id": "zermatt", "name": "Zermatt", "latitude": 45.97, "longitude": 7.74,
                "base_elevation": 1620, "peak_elevation": 3883,
            }),
        ]
        calls: list[str] = []

        def fake_fetch(url: str, **_: object) -> list[dict[str, object]]:
            calls.append(url)
            if len(calls) == 1:
                raise RuntimeError("transient batch error")
            return [{"hourly": {}}, {"hourly": {}}, {"hourly": {}}]

        with mock.patch.object(fetch_all_trackers, "fetch_json", side_effect=fake_fetch):
            result = fetch_all_trackers.fetch_forecasts_batched(geoms, past_days=8, batch_size=10, pace_seconds=0)

        self.assertEqual(set(result.keys()), {"meribel", "zermatt"})
        self.assertEqual(len(calls), 3)
        self.assertIn("past_days=8", calls[0])

    def test_build_extended_payload_sets_source_and_only_includes_real_anomalies(self) -> None:
        now = datetime(2026, 12, 1, 5, 16, tzinfo=timezone.utc)
        extended = [
            {"slug": "soelden", "tracker_id": "solden", "base_elevation": 1377, "peak_elevation": 3340},
            {"slug": "alpe-dhuez", "tracker_id": "alpe-dhuez", "base_elevation": 1100, "peak_elevation": 3330},
        ]
        metrics = {
            "solden": {
                "mid_elevation": 2675, "current_snowfall_cm": 15.0, "snowfall_base_cm": 5.0, "snowfall_peak_cm": 20.0,
                "snowfall_3d_cm": 6.5, "snowfall_3d_base_cm": 2.0, "snowfall_3d_peak_cm": 9.5,
                "snow_anomaly_pct": 12.5, "avg_freezing_level_m": 1800,
                "snow_depth_cm": 68.0, "snow_depth_base_cm": 25.0, "snow_depth_peak_cm": 102.0,
                "baseline_snowfall_cm": 20.0, "baseline_snow_depth_cm": 70.0,
            },
            "alpe-dhuez": {
                "mid_elevation": 2215, "current_snowfall_cm": 40.0, "snowfall_base_cm": 10.0, "snowfall_peak_cm": 55.0,
                "snowfall_3d_cm": 14.0, "snowfall_3d_base_cm": 4.0, "snowfall_3d_peak_cm": 21.0,
                "snow_anomaly_pct": 0.0, "avg_freezing_level_m": 1950,
                "snow_depth_cm": 95.0, "snow_depth_base_cm": 22.0, "snow_depth_peak_cm": 175.0,
                "baseline_snowfall_cm": 0.0, "baseline_snow_depth_cm": 0.0,
            },
        }
        payload = build_extended_payload(
            extended, metrics, public_ids={"solden"}, personal_ids=set(), climatology_ids={"solden"}, now_utc=now
        )
        self.assertEqual(payload["resort_count"], 2)
        self.assertEqual(payload["resorts"]["soelden"]["source"], "public")
        self.assertEqual(payload["resorts"]["soelden"]["snow_anomaly_pct"], 12.5)
        self.assertEqual(payload["resorts"]["soelden"]["snowfall_3d_cm"], 6.5)
        self.assertEqual(payload["resorts"]["soelden"]["snowfall_3d_base_cm"], 2.0)
        self.assertEqual(payload["resorts"]["soelden"]["snowfall_3d_peak_cm"], 9.5)
        self.assertEqual(payload["resorts"]["alpe-dhuez"]["source"], "extended")
        self.assertEqual(payload["resorts"]["alpe-dhuez"]["snowfall_3d_cm"], 14.0)
        self.assertNotIn("snow_anomaly_pct", payload["resorts"]["alpe-dhuez"])

        pub_payload, _ = build_public_payloads([{"id": "solden", "name": "Sölden"}], metrics, {"history": []}, now)
        pers_payload, _ = build_personal_payloads([{"id": "solden", "name": "Sölden"}], metrics, {"history": []}, now)
        for feed in (pub_payload, pers_payload):
            row = feed["resorts"][0]
            self.assertEqual(row["snowfall_3d_cm"], 6.5)
            self.assertEqual(row["snowfall_3d_base_cm"], 2.0)
            self.assertEqual(row["snowfall_3d_peak_cm"], 9.5)
            self.assertEqual(row["current_snowfall_cm"], 15.0)

    def test_validation_rejects_invalid_or_exceeding_3d_snowfall(self) -> None:
        bad_row = {
            "id": "meribel",
            "snow_depth_cm": 90.0,
            "snow_depth_base_cm": 30.0,
            "snow_depth_peak_cm": 140.0,
            "current_snowfall_cm": 10.0,
            "snowfall_base_cm": 4.0,
            "snowfall_peak_cm": 15.0,
            "snowfall_3d_cm": 12.5,
            "snowfall_3d_base_cm": -1.0,
            "snowfall_3d_peak_cm": 10.0,
            "baseline_snowfall_cm": 20.0,
            "baseline_snow_depth_cm": 80.0,
        }
        errors = validate_tracker_results([bad_row], 1, 0, date(2026, 12, 20), "public-tracker")
        self.assertTrue(any("snowfall_3d_cm=12.5 exceeds current_snowfall_cm=10.0" in e for e in errors))
        self.assertTrue(any("invalid snowfall_3d_base_cm=-1.0" in e for e in errors))

    def test_build_extended_catalogue_filters_closed_and_includes_la_grave(self) -> None:
        master = [
            {"slug": "alpe-dhuez", "name": "Alpe d'Huez", "country": "France", "lat": 45.09, "lng": 6.07, "elevationBaseM": 1100, "elevationPeakM": 3330, "runsKm": 250, "isClosed": False},
            {"slug": "la-grave", "name": "La Grave", "country": "France", "lat": 45.04, "lng": 6.30, "elevationBaseM": 1450, "elevationPeakM": 3550, "runsKm": None, "isClosed": False},
            {"slug": "tiny-hill", "name": "Tiny Hill", "country": "Austria", "lat": 47.0, "lng": 12.0, "elevationBaseM": 800, "elevationPeakM": 1400, "runsKm": 15, "isClosed": False},
            {"slug": "kanin", "name": "Kanin", "country": "Slovenia", "lat": 46.3, "lng": 13.4, "elevationBaseM": 436, "elevationPeakM": 2293, "runsKm": 60, "isClosed": True},
        ]
        cat = build_extended_catalogue(master, [], [], min_runs_km=50)
        self.assertEqual([r["slug"] for r in cat["resorts"]], ["alpe-dhuez", "la-grave"])

    def test_glacier_3000_gstaad_and_villars_geometry_and_elevation_bootstrap(self) -> None:
        g3000 = resolve_resort_geometry({
            "slug": "glacier-3000", "tracker_id": "glacier-3000", "name": "Glacier 3000",
            "latitude": 46.3547, "longitude": 7.2036, "base_elevation": 1300, "peak_elevation": 3000,
        })
        self.assertEqual((g3000["base_elev"], g3000["mid_elev"], g3000["peak_elev"]), (1300, 2150, 3000))
        self.assertEqual((g3000["peak_lat"], g3000["peak_lon"]), (46.3267, 7.2031))
        self.assertTrue(g3000["is_glacier_peak"])
        self.assertFalse(g3000["is_glacier_mid"])

        gstaad = resolve_resort_geometry({
            "slug": "gstaad", "tracker_id": "gstaad", "name": "Gstaad",
            "latitude": 46.4722, "longitude": 7.2887, "base_elevation": 1000, "peak_elevation": 2151,
        })
        self.assertEqual((gstaad["base_elev"], gstaad["mid_elev"], gstaad["peak_elev"]), (1000, 1576, 2151))
        self.assertFalse(gstaad["is_glacier_peak"])

        villars = resolve_resort_geometry({
            "slug": "villars-gryon", "tracker_id": "villars-gryon", "name": "Villars-Gryon",
            "latitude": 46.3289, "longitude": 7.1096, "base_elevation": 1200, "peak_elevation": 2120,
        })
        self.assertEqual((villars["base_elev"], villars["mid_elev"], villars["peak_elev"]), (1200, 1660, 2120))
        self.assertFalse(villars["is_glacier_peak"])

        now = datetime(2026, 12, 22, 5, 15, tzinfo=timezone.utc)
        fresh_with_old_elev = {
            "base": {"season": "2026-2027", "last_hour": "2026-12-21T10:00", "pack_cm": 5.0, "elev_m": 1000},
            "mid": {"season": "2026-2027", "last_hour": "2026-12-21T10:00", "pack_cm": 97.8, "elev_m": 2000},
            "peak": {"season": "2026-2027", "last_hour": "2026-12-21T10:00", "pack_cm": 27.5, "elev_m": 3000},
        }
        expected_new = {"base": 1000, "mid": 1576, "peak": 2151}
        expected_old = {"base": 1000, "mid": 2000, "peak": 3000}
        self.assertFalse(needs_bootstrap(fresh_with_old_elev, "2026-2027", now, expected_elevs=expected_old))
        self.assertTrue(needs_bootstrap(fresh_with_old_elev, "2026-2027", now, expected_elevs=expected_new))

        # Backwards-compatible: legacy state without elev_m does not trigger elevation-mismatch bootstrap.
        legacy_fresh = {
            t: {"season": "2026-2027", "last_hour": "2026-12-21T10:00", "pack_cm": 50.0}
            for t in ("base", "mid", "peak")
        }
        self.assertFalse(needs_bootstrap(legacy_fresh, "2026-2027", now, expected_elevs=expected_new))

        # simulate_piste_snowpack ignores prior pack_cm when elev_m changed and records the new elev_m.
        times = _hourly_series("2026-12-15T00:00", 7 * 24)
        pack, state = simulate_piste_snowpack(
            times, [0.0] * len(times), [-2.0] * len(times),
            elev_m=1576, end_idx=len(times), prior_state=fresh_with_old_elev["mid"],
            now_utc=now,
        )
        assert state is not None
        self.assertEqual(pack, 0.0)
        self.assertEqual(state["elev_m"], 1576)

    def test_apply_base_tier_nwp_guard_blocks_warm_valley_bleed_with_light_snow(self) -> None:
        # Stubai / Ischgl / St. Anton pattern: freezing line >250 m above village and <2 cm modelled.
        stubai = apply_base_tier_nwp_guard(
            raw_depth_cm=79.0, modelled_depth_cm=1.2, elev_m=1695,
            avg_freezing_m=2322.0, snow_cm=1.6, is_base_tier=True,
        )
        ischgl = apply_base_tier_nwp_guard(
            raw_depth_cm=59.0, modelled_depth_cm=1.0, elev_m=1400,
            avg_freezing_m=2007.0, snow_cm=1.3, is_base_tier=True,
        )
        st_anton = apply_base_tier_nwp_guard(
            raw_depth_cm=38.0, modelled_depth_cm=0.8, elev_m=1304,
            avg_freezing_m=2013.0, snow_cm=1.3, is_base_tier=True,
        )
        # Deeper warm-valley pack (>=2 cm modelled) still permits up to 5 cm of recent base snow.
        obertauern_mild = apply_base_tier_nwp_guard(
            raw_depth_cm=46.0, modelled_depth_cm=25.3, elev_m=1630,
            avg_freezing_m=2110.0, snow_cm=3.9, is_base_tier=True,
        )
        self.assertEqual(stubai, 1.2)
        self.assertEqual(ischgl, 1.0)
        self.assertEqual(st_anton, 0.8)
        self.assertEqual(obertauern_mild, 29.2)

    def test_apply_base_tier_nwp_guard_preserves_cold_high_snowy_villages(self) -> None:
        # Cold high-altitude villages with deep modelled snowpacks keep realistic raw depths.
        val_thorens = apply_base_tier_nwp_guard(
            raw_depth_cm=140.0, modelled_depth_cm=124.2, elev_m=2300,
            avg_freezing_m=2200.0, snow_cm=19.0, is_base_tier=True,
        )
        avoriaz = apply_base_tier_nwp_guard(
            raw_depth_cm=155.0, modelled_depth_cm=135.1, elev_m=1800,
            avg_freezing_m=1700.0, snow_cm=33.5, is_base_tier=True,
        )
        obertauern_cold = apply_base_tier_nwp_guard(
            raw_depth_cm=45.0, modelled_depth_cm=28.0, elev_m=1630,
            avg_freezing_m=1500.0, snow_cm=12.0, is_base_tier=True,
        )
        self.assertEqual(val_thorens, 140.0)
        self.assertEqual(avoriaz, 155.0)
        self.assertEqual(obertauern_cold, 45.0)

    def test_apply_base_tier_nwp_guard_caps_steep_canyon_divergence(self) -> None:
        # Obergurgl pattern: freezing line within 250 m of village, raw NWP triples modelled pack.
        obergurgl = apply_base_tier_nwp_guard(
            raw_depth_cm=76.0, modelled_depth_cm=15.7, elev_m=1930,
            avg_freezing_m=2092.0, snow_cm=2.3, is_base_tier=True,
        )
        self.assertEqual(obergurgl, 35.7)

        # Bare canyon village (<2 cm modelled) with freezing line just above base (Saas-Fee pattern).
        saas_fee = apply_base_tier_nwp_guard(
            raw_depth_cm=79.0, modelled_depth_cm=0.1, elev_m=1800,
            avg_freezing_m=2044.0, snow_cm=0.1, is_base_tier=True,
        )
        self.assertEqual(saas_fee, 0.2)

    def test_apply_base_tier_nwp_guard_ignores_non_base_tiers_and_isolates_state(self) -> None:
        # Mid and peak tiers (is_base_tier=False) must pass through untouched.
        mid_depth = apply_base_tier_nwp_guard(
            raw_depth_cm=95.0, modelled_depth_cm=15.0, elev_m=2100,
            avg_freezing_m=2600.0, snow_cm=1.5, is_base_tier=False,
        )
        self.assertEqual(mid_depth, 95.0)

        # End-to-end check: extract_tier_metrics applies the guard and keeps state['pack_cm'] isolated.
        times = _hourly_series("2026-12-15T00:00", 8 * 24)
        snow = [0.0] * len(times)
        snow[-5] = 1.6
        hourly = {
            "time": times,
            "snowfall": snow,
            "precipitation": snow,
            "freezing_level_height": [2320.0] * len(times),
            "snow_depth": [0.79] * len(times),
            "temperature_2m": [2.0] * len(times),
        }
        metrics, state = extract_tier_metrics(
            hourly,
            elev_m=1695,
            utc_offset_seconds=3600,
            is_base_tier=True,
            now_utc=datetime(2026, 12, 23, 5, 15, tzinfo=timezone.utc),
        )
        assert state is not None
        self.assertLessEqual(metrics["depth_cm"], 3.0)
        self.assertLess(state["pack_cm"], 2.0)


if __name__ == "__main__":
    unittest.main()
