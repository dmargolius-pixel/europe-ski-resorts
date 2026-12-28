#!/usr/bin/env python3
"""Tier 1 catalogue self-consistency and optional v2 parity check for europe-ski-resorts.

Always validates local extended-resorts.json, resorts.json (41 benchmarks),
tracker_lib.RESORT_GEO_OVERRIDES, and data/snowpack-state.json without network
access or PATs. When --v2-resorts <path> or --v2-url <url> is explicitly passed,
also runs cross-repo parity checks against europe-ski-v2/src/data/resorts.json.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))
import tracker_lib  # noqa: E402


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def load_v2_resorts(path: str | None, url: str | None) -> tuple[list[dict] | None, str | None]:
    if path:
        return json.loads(Path(path).read_text(encoding="utf-8")), None
    if not url:
        return None, None
    req = urllib.request.Request(url, headers={"User-Agent": "europe-ski-parity-check/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8")), None
    except urllib.error.HTTPError as err:
        return None, f"Failed to fetch v2 resorts from {url}: HTTP {err.code} {err.reason}"
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as err:
        return None, f"Failed to fetch v2 resorts from {url}: {err}"


def check_catalogue(root: Path, v2_resorts: list[dict] | None = None) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []

    ext_doc = json.loads((root / "extended-resorts.json").read_text(encoding="utf-8"))
    ext_resorts = ext_doc.get("resorts", [])
    bench_resorts = json.loads((root / "resorts.json").read_text(encoding="utf-8"))
    pers_path = root / "private-data" / "personal-resorts.json"
    pers_resorts = json.loads(pers_path.read_text(encoding="utf-8")) if pers_path.exists() else []
    state_path = root / "data" / "snowpack-state.json"
    state_keys = (
        set(json.loads(state_path.read_text(encoding="utf-8")).get("resorts", {}).keys())
        if state_path.exists()
        else set()
    )

    actual_countries = sorted({r.get("country", "") for r in ext_resorts if r.get("country")})
    if ext_doc.get("resort_count") != len(ext_resorts):
        errors.append(f"extended-resorts.json resort_count={ext_doc.get('resort_count')} != actual {len(ext_resorts)}.")
    if ext_doc.get("country_count") != len(actual_countries):
        errors.append(f"extended-resorts.json country_count={ext_doc.get('country_count')} != actual {len(actual_countries)}.")

    ext_by_slug: dict[str, dict] = {}
    seen_tids: set[str] = set()
    for r in ext_resorts:
        slug = r.get("slug")
        tid = r.get("tracker_id")
        if not slug or slug in ext_by_slug:
            errors.append(f"Missing or duplicate slug in extended-resorts.json: {slug!r}")
            continue
        ext_by_slug[slug] = r
        if not tid or tid in seen_tids:
            errors.append(f"Missing or duplicate tracker_id in extended-resorts.json: {tid!r} ({slug})")
        else:
            seen_tids.add(tid)

        lat, lon = r.get("latitude"), r.get("longitude")
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)) or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            errors.append(f"{slug}: invalid coordinates ({lat!r}, {lon!r}).")
        base_m, peak_m = r.get("base_elevation") or 0, r.get("peak_elevation") or 0
        if base_m <= 0 or peak_m <= base_m:
            errors.append(f"{slug}: invalid elevations base={base_m}m peak={peak_m}m.")

    legacy_ids = {r["id"] for r in bench_resorts} | {r["id"] for r in pers_resorts}
    all_tids = seen_tids | legacy_ids

    orphan_overrides = sorted(set(tracker_lib.RESORT_GEO_OVERRIDES) - all_tids)
    if orphan_overrides:
        errors.append(f"Orphan RESORT_GEO_OVERRIDES key(s) in tracker_lib.py: {orphan_overrides}")

    orphan_state = sorted(state_keys - all_tids)
    if orphan_state:
        warnings.append(f"Orphan key(s) in data/snowpack-state.json ({len(orphan_state)}): {orphan_state[:10]}")

    if v2_resorts is None:
        return errors, warnings

    v2_by_slug = {r["slug"]: r for r in v2_resorts}
    open_slugs = {r["slug"] for r in v2_resorts if not r.get("isClosed")}
    closed_slugs = {r["slug"] for r in v2_resorts if r.get("isClosed")}
    ext_slugs = set(ext_by_slug)

    if closed_in_ext := sorted(ext_slugs & closed_slugs):
        errors.append(f"Closed v2 resort(s) still in extended-resorts.json: {closed_in_ext}")
    if unknown_in_ext := sorted(ext_slugs - set(v2_by_slug)):
        errors.append(f"extended-resorts.json slug(s) missing from v2 resorts.json: {unknown_in_ext}")
    if closed_in_state := sorted(closed_slugs & state_keys):
        errors.append(f"Closed v2 resort(s) still in data/snowpack-state.json: {closed_in_state}")

    missing_glaciers = [
        r["slug"]
        for r in v2_resorts
        if not r.get("isClosed")
        and "Glacier Skiing" in (r.get("characteristics") or [])
        and (ext_by_slug.get(r["slug"]) or {}).get("tracker_id", r["slug"]) not in tracker_lib.RESORT_GEO_OVERRIDES
    ]
    if missing_glaciers:
        errors.append(f"Glacier Skiing resort(s) missing from RESORT_GEO_OVERRIDES: {sorted(missing_glaciers)}")

    if missing_open := sorted(open_slugs - ext_slugs):
        warnings.append(f"Open v2 resort(s) missing from extended-resorts.json ({len(missing_open)}): {missing_open[:10]}")

    runs_diffs, geo_diffs = [], []
    for slug, er in ext_by_slug.items():
        vr = v2_by_slug.get(slug)
        if not vr:
            continue
        if vr.get("runsKm") != er.get("runs_km"):
            runs_diffs.append(f"{slug} (v2={vr.get('runsKm')}, ext={er.get('runs_km')})")
        if er["tracker_id"] in legacy_ids:
            continue
        dist = haversine_km(vr["lat"], vr["lng"], er["latitude"], er["longitude"])
        if dist > 0.5 or vr["elevationBaseM"] != er["base_elevation"] or vr["elevationPeakM"] != er["peak_elevation"]:
            geo_diffs.append(f"{slug} (dist={dist:.2f}km)")

    if runs_diffs:
        warnings.append(f"runsKm drift between v2 and extended-resorts.json ({len(runs_diffs)}): {', '.join(runs_diffs[:10])}")
    if geo_diffs:
        warnings.append(f"Non-benchmark coord/elevation drift ({len(geo_diffs)}): {', '.join(geo_diffs[:10])}")

    return errors, warnings


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate europe-ski-resorts catalogue integrity and optional v2 parity.")
    parser.add_argument("--root", default=".", help="europe-ski-resorts repo root")
    parser.add_argument("--v2-resorts", default=None, help="Optional local path to europe-ski-v2/src/data/resorts.json")
    parser.add_argument("--v2-url", default=None, help="Optional explicit URL to europe-ski-v2 resorts.json")
    parser.add_argument("--summary-out", default=None)
    args = parser.parse_args()

    v2_resorts, fetch_err = load_v2_resorts(args.v2_resorts, args.v2_url)
    if fetch_err:
        print(f"ERROR: {fetch_err}", file=sys.stderr)
        return 1

    errors, warnings = check_catalogue(Path(args.root).resolve(), v2_resorts)
    mode = "self-consistency + v2 parity" if v2_resorts is not None else "self-consistency only"
    lines = [
        f"### Catalogue Integrity Check ({mode})",
        f"- **Hard errors:** {len(errors)}",
        f"- **Soft warnings:** {len(warnings)}",
    ]
    if errors:
        lines.extend(["", "#### Errors", *(f"- {e}" for e in errors)])
    if warnings:
        lines.extend(["", "#### Warnings", *(f"- {w}" for w in warnings)])
    md = "\n".join(lines) + "\n"

    if args.summary_out:
        Path(args.summary_out).write_text(md, encoding="utf-8")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(md + "\n")
    print(md)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
