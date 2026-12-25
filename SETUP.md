# Setup & Deployment

GeoSync has two pieces:

1. **`tracker/`** — A lightweight Docker service (run on your NAS, home server or Mac) that subscribes to Home Assistant's WebSocket API and archives your phone's GPS updates permanently in SQLite.
2. **`app/` + `bridge/`** — A local macOS web UI + native Swift PhotoKit helper (`GeoBridge.app`) that runs on the Mac holding your Apple Photos library.

## 1. Permanent Home Assistant GPS Archiver (`tracker/`)

Home Assistant's default recorder purges state history after 10 days. Raising global `purge_keep_days` across thousands of entities balloons `home-assistant_v2.db`. Running `geosync-tracker` instead keeps only your GPS `device_tracker` points forever (~2–5 MB/year).

1. Create a Long-Lived Access Token in Home Assistant (**Profile → Security → Long-Lived Access Tokens**).
2. Find your phone's GPS entity ID in Home Assistant (usually `device_tracker.<your_iphone>` with `source_type: gps` and location permission set to **Always** in the HA Companion App).
3. Deploy the container:

```sh
cd tracker
cat > .env <<'EOF'
HA_URL=http://homeassistant.local:8123
HA_TOKEN=your_long_lived_access_token
TRACKED_ENTITIES=device_tracker.my_iphone
PRIMARY_ENTITY=device_tracker.my_iphone
INITIAL_BACKFILL_DAYS=14
PHOTOS_HOST_DIR=/path/to/icloudpd/photos
TZ=America/Los_Angeles
EOF
chmod 600 .env
docker compose up -d --build
```

On startup, `geosync-tracker` backfills whatever history Home Assistant still holds, opens a live WebSocket stream for `state_changed` events and runs a periodic reconciliation check every 6 hours.

Verify health and GPX export:

```sh
curl http://your-nas:8842/api/health
curl "http://your-nas:8842/api/export.gpx?start=2026-01-01T00:00:00Z" -o track.gpx
```

### Optional: `icloudpd` EXIF Enrichment & Immich `.xmp` Sidecars

If you run `boredazfcuk/icloudpd` (or similar) with a `YYYY/MM/DD/` folder structure, set `PHOTOS_HOST_DIR` in `tracker/.env` to your downloaded photos directory:

- **EXIF lookup (`POST /api/exif/lookup`):** Reads camera `Make`, `Model`, `LensModel`, `Software` and `OffsetTimeOriginal` via `exiftool` (cached in SQLite) for cloud-only Mac Photos assets without triggering iCloud downloads.
- **Sidecar sync (`POST /api/sidecars/write`):** Writes `<original_filename>.xmp` next to the file when enabled in the Apply dialog. Original media files are never modified, preserving `icloudpd`'s `name-size-dedup-with-suffix` policy.

## 2. macOS Review Studio (`app/` + `bridge/`)

On the Mac with your System Photo Library:

```sh
cp .env.example .env
# Edit .env: set TRACKER_URL=http://your-nas:8842 (and optional CARTO_API_KEY)
./run.sh
```

`run.sh` creates `.venv`, compiles and ad-hoc signs `bridge/GeoBridge.app`, and starts the local review server at `http://127.0.0.1:8790`.

### macOS Photos Permission Notes

- Open `http://127.0.0.1:8790` and click **Grant Photos Access** (or run `open bridge/GeoBridge.app`).
- macOS attributes PhotoKit TCC permission to `GeoBridge.app` when launched through LaunchServices (`open -W -n GeoBridge.app --args ...`), which `app/bridge_client.py` uses automatically.
- If you rebuild `GeoBridge.app` later, macOS may ask you to approve Photos access again because the ad-hoc binary signature changes.

### Optional: CARTO Basemaps API Key

The map uses CARTO Voyager and Dark Matter raster tiles. To avoid anonymous rate limits, create a free CARTO Basemaps key and add `CARTO_API_KEY=...` to `.env`.

## 3. Privacy & Network Hygiene

- Keep `WEB_HOST=127.0.0.1` so the PhotoKit control surface is only reachable on your Mac.
- Keep `geosync-tracker` (`:8842`) on your LAN only; do not expose your permanent GPS history to the public internet without authentication.
- `.env` and `tracker/.env` are gitignored. Never commit tokens or coordinates.
