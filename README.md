![GeoSync — Your camera forgot GPS. Your phone didn't. Self-hosted map review for Apple Photos.](docs/geosync.svg)

**GeoSync matches untagged photos from your dedicated cameras in Apple Photos against your iPhone photos and a permanent Home Assistant GPS timeline.** Keep importing SD cards into Apple Photos the way you already do. Open the local review studio, inspect every proposed pin on a map and commit approved locations through Apple's official PhotoKit API.

[Matching rules](MATCHING_LOGIC.md) &nbsp; · &nbsp; [Setup & Docker](SETUP.md) &nbsp; · &nbsp; [Safety guarantees](#safety-guarantees) &nbsp; · &nbsp; [Run it locally](#run-it-locally)

- **Camera Bluetooth GPS dropped out again?** GeoSync pairs untagged Sony, Nikon, Fujifilm, Leica and Canon photos with your iPhone's GPS trail. No separate pre-import workflow and no extra phone tracking app.
- **Home Assistant purges history after 10 days?** The bundled Docker tracker subscribes to Home Assistant over WebSocket and archives your `device_tracker` coordinates permanently into SQLite (a few MB per year) without bloating `home-assistant_v2.db`.
- **Shared Library photos from someone else's phone?** GeoSync cross-checks iPhone photo anchors against your Home Assistant track and physical travel speeds, filtering out photos taken miles away by another device.
- **Worried about breaking a multi-gigabyte iCloud Photos library?** GeoSync never edits `Photos.sqlite` directly and never modifies master files inside `.photoslibrary`. Every write goes through Apple's official `PHAssetChangeRequest.location` API, with a 1-photo Canary mode, Dry Run and per-batch Rollback.

## How GeoSync works with Apple Photos

Say you spend a weekend shooting on a Sony or Fuji camera while your iPhone stays in your pocket. You import the camera photos into Apple Photos as usual.

1. **Scan & match** reads a date range through `GeoBridge.app` (official macOS PhotoKit) with `isNetworkAccessAllowed = false` so Optimize Mac Storage never downloads full-resolution RAWs from iCloud. If you run `icloudpd` on a NAS, GeoSync enriches cloud-only photos with exact camera, lens and timezone EXIF straight from the NAS.
2. **Review on the map** plots your Home Assistant GPS track, verified iPhone photo anchors and proposed camera matches side by side. High-confidence matches are pre-selected; ambiguous gaps stay unchecked with one-click before/after stop buttons, and any pin can be dragged manually.
3. **Canary test & apply** lets you write a single photo first, verify it shows up on Apple Photos Maps and syncs to your iPhone via iCloud, and test **Revert** before applying the rest in small chunked transactions (25 assets per batch).

![How GeoSync combines Home Assistant GPS, iPhone photos and optional icloudpd EXIF into a local map review studio, then writes safely through Apple PhotoKit and optional Immich XMP sidecars.](docs/how-it-works.svg)

## When does GeoSync match a photo, and when does it stop?

Naive GPX interpolation breaks on real trips because iOS pauses background GPS while you stay at a hotel or restaurant. GeoSync separates stationary dwells from travel segments and refuses to auto-select uncertain gaps.

| Situation | Result | Confidence | Why |
| --- | --- | --- | --- |
| iPhone photo within 5 min | Snaps (or interpolates if bracketed) | **High** | Your phone was literally in your hand at that spot. |
| 2–24 hr HA gap, endpoints < 200 m apart | Stationary dwell centroid | **High** | The HA iOS app wakes on exit; silence between matching coordinates means you stayed put. |
| 4 min HA gap while driving | Linear interpolation | **Medium** | Accurate along the road, flagged for quick visual review. |
| 2 hr gap, endpoints 3 km apart | Refuses to guess | **Low (unchecked)** | Could belong to either stop; pick Before/After or drag the pin. |
| Shared Library iPhone photo 78 km away | Anchor rejected | **Filtered** | Disagrees with your HA track and physical travel speed. |
| Screenshot, film scan (`NegPy`/`VueScan`), or saved image | Excluded | **Skipped** | Never tags screenshots, scans or EXIF-less downloads. |

[See the tests for every row above](tests/test_matcher.py) or [read the matching rules](MATCHING_LOGIC.md).

## Apple Photos vs. NAS / Immich sidecars

If you mirror iCloud Photos to a NAS with `icloudpd` and index it in Immich, Apple Photos' PhotoKit updates sync across your Apple devices but do not rewrite the files `icloudpd` already downloaded. GeoSync can keep both in sync without breaking `icloudpd` deduplication.

| | Apple Photos (PhotoKit) | NAS / Immich (`.xmp` sidecars) |
| --- | --- | --- |
| How it writes | `PHAssetChangeRequest.location` | Writes `<filename>.xmp` next to the original |
| Touches original bytes? | No | No (preserves `icloudpd` `name-size-dedup-with-suffix`) |
| Existing GPS | Never overwritten | Skips if a `.xmp` sidecar already exists |
| Sync & reverse geocoding | Automatic via iCloud Photos | Native Immich sidecar support |
| Rollback | Resets `location = nil` if pin is unchanged (< 50 m) | Deletes only `.xmp` files tagged `CreatorTool="GeoSync"` |

## Safety guarantees

Every safeguard lives in both the Python matcher and the compiled Swift `GeoBridge.app` binary:

- **No raw database writes:** Never opens or edits `Photos.sqlite` directly.
- **Never-overwrite invariant:** Re-checks `asset.location == nil` inside PhotoKit right before committing. Photos that already have GPS are skipped automatically.
- **No iCloud download storms:** EXIF reads set `isNetworkAccessAllowed = false`.
- **Chunked commits:** Writes at most 25–50 assets per `performChangesAndWait` transaction with a short pause between chunks, halting immediately on any PhotoKit error.
- **Immutable rollback logs:** Every applied batch writes `data/rollbacks/batch_<timestamp>.json` so any batch can be reverted cleanly in one click.

## Run it locally

Requires macOS 13+ with Xcode Command Line Tools (`swiftc`), Python 3.11+ and Docker (for the optional NAS GPS archiver).

```sh
git clone https://github.com/rohanpandula/photos-geosync.git
cd photos-geosync
cp .env.example .env
./run.sh
```

Open [http://127.0.0.1:8790](http://127.0.0.1:8790), click **Grant Photos Access** once so macOS registers `GeoBridge.app`, then click **Scan & Match Photos**.

To archive Home Assistant GPS permanently on a NAS or server (so you never lose tracks after HA's 10-day recorder purge):

```sh
cd tracker
cp ../.env.example .env   # set HA_URL, HA_TOKEN, TRACKED_ENTITIES
docker compose up -d --build
```

Run the test suite:

```sh
.venv/bin/pytest -v
```

GeoSync is an independent project with no affiliation with Apple, Home Assistant or Immich.

[Setup & Docker](SETUP.md) · [Matching rules](MATCHING_LOGIC.md) · [MIT License](LICENSE)
