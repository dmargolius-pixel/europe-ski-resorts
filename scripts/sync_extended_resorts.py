"""Generate extended-resorts.json for europe-ski-resorts from europe-ski-v2/src/data/resorts.json.

Selects all open resorts with runsKm >= --min-runs-km (default 50 for Phase 1; pass 0 for Phase 2
all-436 coverage), plus all existing public (41) and personal (10) tracked resorts and La Grave.
"""

from __future__ import annotations

import argparse
import json
import re
import unicodedata
from pathlib import Path
from typing import Any

LEGACY_TRACKER_ID_TO_SLUG: dict[str, str] = {
    "grindelwald": "grindelwald-wengen",
    "st-anton": "st-anton-am-arlberg",
    "kitzbuhel": "kitzbuehel",
    "solden": "soelden",
    "obergurgl": "obergurgl-hochgurgl",
    "cortina": "cortina-dampezzo",
    "val-gardena": "val-gardena-selva-ortisei-s-cristina",
    "3-zinnen": "3-zinnen-dolomites",
    "garmisch": "garmisch-partenkirchen",
    "kaprun": "kitzsteinhorn-kaprun",
    "belle-plagne": "la-plagne",
    "saalbach-leogang": "leogang",
}

ALWAYS_INCLUDE_SLUGS: tuple[str, ...] = ("la-grave",)


def _norm_name(value: str) -> str:
    decomposed = unicodedata.normalize("NFD", value)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", stripped.lower()).strip()


def build_extended_catalogue(
    master_resorts: list[dict[str, Any]],
    public_resorts: list[dict[str, Any]],
    personal_resorts: list[dict[str, Any]],
    min_runs_km: int = 50,
) -> dict[str, Any]:
    by_slug = {r["slug"]: r for r in master_resorts}
    by_norm = {_norm_name(r["name"]): r for r in master_resorts}

    # Map canonical master slug -> existing tracker entry (public takes precedence over personal).
    existing_by_slug: dict[str, dict[str, Any]] = {}
    for entry in [*public_resorts, *personal_resorts]:
        rid = entry["id"]
        target_slug = LEGACY_TRACKER_ID_TO_SLUG.get(rid, rid)
        matched = by_slug.get(target_slug) or by_norm.get(_norm_name(entry["name"]))
        if not matched:
            raise ValueError(f"Could not match existing tracker resort {rid!r} ({entry['name']!r}) to master dataset.")
        if matched["slug"] not in existing_by_slug:
            existing_by_slug[matched["slug"]] = entry

    selected: list[dict[str, Any]] = []
    for resort in sorted(master_resorts, key=lambda r: (r["country"], r["name"])):
        if resort.get("isClosed"):
            continue
        slug = resort["slug"]
        runs_km = resort.get("runsKm")
        in_existing = slug in existing_by_slug
        in_threshold = isinstance(runs_km, (int, float)) and runs_km >= min_runs_km
        in_special = slug in ALWAYS_INCLUDE_SLUGS
        if not (in_existing or in_threshold or in_special):
            continue

        existing = existing_by_slug.get(slug)
        if existing:
            selected.append({
                "slug": slug,
                "tracker_id": existing["id"],
                "name": resort["name"],
                "country": resort["country"],
                "latitude": existing["latitude"],
                "longitude": existing["longitude"],
                "base_elevation": existing["base_elevation"],
                "peak_elevation": existing["peak_elevation"],
                "runs_km": runs_km,
            })
        else:
            selected.append({
                "slug": slug,
                "tracker_id": slug,
                "name": resort["name"],
                "country": resort["country"],
                "latitude": round(float(resort["lat"]), 4),
                "longitude": round(float(resort["lng"]), 4),
                "base_elevation": int(resort["elevationBaseM"]),
                "peak_elevation": int(resort["elevationPeakM"]),
                "runs_km": runs_km,
            })

    scope_label = (
        "All open European resorts"
        if min_runs_km <= 0
        else f"Open resorts with >= {min_runs_km} km runs plus 41 Alpine benchmarks and La Grave"
    )
    countries = sorted({r["country"] for r in selected})
    return {
        "schema_version": 1,
        "min_runs_km": min_runs_km,
        "scope": scope_label,
        "resort_count": len(selected),
        "country_count": len(countries),
        "countries": countries,
        "resorts": selected,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate extended-resorts.json from master resorts.json.")
    parser.add_argument("--master", required=True, help="Path to europe-ski-v2/src/data/resorts.json.")
    parser.add_argument("--root", default=".", help="europe-ski-resorts repo root.")
    parser.add_argument("--min-runs-km", type=int, default=50, help="Minimum runsKm threshold (0 = all open resorts).")
    parser.add_argument("--output", default="extended-resorts.json", help="Output JSON path relative to --root.")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    master = json.loads(Path(args.master).resolve().read_text(encoding="utf-8"))
    pub = json.loads((root / "resorts.json").read_text(encoding="utf-8"))
    pers_path = root / "private-data" / "personal-resorts.json"
    pers = json.loads(pers_path.read_text(encoding="utf-8")) if pers_path.exists() else []

    catalogue = build_extended_catalogue(master, pub, pers, min_runs_km=args.min_runs_km)
    out = Path(args.output)
    if not out.is_absolute():
        out = root / out
    out.write_text(json.dumps(catalogue, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(
        f"Wrote {catalogue['resort_count']} resorts across {catalogue['country_count']} countries "
        f"(min_runs_km={args.min_runs_km}) to {out}.",
        flush=True,
    )


if __name__ == "__main__":
    main()
