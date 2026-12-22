# AGENTS.md - europe-ski-resorts

This repository is the automated Python snow and weather data pipeline powering `europe-ski.com` (whose Astro frontend lives in `/Users/danielmargolius/europe-ski-v2`).

## 1. Cross-Repo Knowledge Sharing

Always apply the shared global ecosystem rule at `~/.gemini/config/rules/europe-ski-ecosystem.md`.

- **Companion website repo:** `/Users/danielmargolius/europe-ski-v2`
- **Single-conversation resort updates:** When Dan adds or edits resorts, update both `europe-ski-v2/src/data/resorts.json` (via `scripts/sync_sheet_to_json.py`) and this repo's `extended-resorts.json` (plus `RESORT_GEO_OVERRIDES` in `scripts/tracker_lib.py` for glaciers or offset peaks) in the same conversation rather than splitting across two sessions.
- **Public methodology sync:** If you change snowpack modelling rules in `scripts/snowpack_model.py` or coordinate/tier logic in `scripts/tracker_lib.py`, check whether `/Users/danielmargolius/europe-ski-v2/src/pages/weather-tracker/methodology.astro` should be updated to stay accurate.
- **Schema sync:** If you change emitted JSON fields in `scripts/payload_builders.py`, check `europe-ski-v2/src/lib/snow.ts`, `src/lib/resort-snow.ts`, and `src/lib/weather.ts`.

## 2. Pipeline Architecture & Key Files

- `scripts/fetch_all_trackers.py` - main daily collector (`05:15 UTC` via Cloudflare Worker trigger + `07:47 UTC` GitHub Actions fallback). Deduplicates across `resorts.json` (41 public Alpine benchmarks), `private-data/personal-resorts.json` (10 personal watchlist), and `extended-resorts.json` (all active European resorts).
- `scripts/snowpack_model.py` - cumulative seasonal piste snowpack model (`0.78` snowfall settling factor, sub-zero compaction, elevation-adjusted degree-hour melt above `+0.5 °C`, mid-October glacier depot floor, and NWP glacier-mask floor subtraction). Takes `max(raw_depth_cm, modelled_depth_cm)`.
- `scripts/tracker_lib.py` - `RESORT_GEO_OVERRIDES` (true summit/glacier coordinates, operational mid-mountain hubs, `glacier_peak`/`glacier_mid` flags), Open-Meteo HTTP client, ERA5 climatology lookup, and pre-commit validation.
- `data/snowpack-state.json` - persisted seasonal snowpack state so steady-state runs use `past_days=8` and new resorts (or elevation changes) automatically bootstrap with `past_days=60`.
- Published feeds: `data/all-resorts-snow.json`, `data/el-nino-tracker.json`, `data/season-history.json`, `data/personal-tracker.json`, `data/personal-history.json`.

## 3. Verification & Style

- Run `python3 -m unittest discover -s scripts -p 'test_*.py' -v` after any script change.
- Run `python3 scripts/fetch_all_trackers.py --dry-run` before committing large pipeline changes where appropriate.
- Follow British English and Dan's Voice Card (`~/.gemini/config/rules/voice-card.md`) in docs and user-facing notes.
