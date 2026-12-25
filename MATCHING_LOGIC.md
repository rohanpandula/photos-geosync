# Matching Logic

All matching rules live in [app/matcher.py](app/matcher.py) and are covered by [tests/test_matcher.py](tests/test_matcher.py).

## 1. Asset Classification

Before matching timestamps, every scanned `PHAsset` is classified:

- **`iphone_anchor`** — Apple device photo that already has GPS coordinates. Used as a candidate reference anchor.
- **`already_tagged`** — Non-Apple asset that already has GPS. Never modified.
- **`excluded`** — Skipped automatically (visible in the UI's **Excluded** tab):
  - Read-only assets (`can_edit_properties == false`, e.g., Shared Albums)
  - Screenshots (`PHAssetMediaSubtype.photoScreenshot`)
  - Film/flatbed scans (`Software` matching `VueScan`, `NegPy`, `SilverFast`, `Epson Scan`, `Plustek`, `Nikon Scan`)
  - Videos (excluded by default; opt-in via API/config)
  - Untagged Apple device images (excluded by default; opt-in)
  - Images with no camera EXIF and no recognized camera filename/RAW extension (saved images, memes, web downloads)
- **`eligible`** — Dedicated camera photo missing GPS (`location == nil`).

## 2. Outlier & Noise Filtering

1. **HA accuracy filter:** Drops Home Assistant points with `gps_accuracy > 100 m` (default) so indoor cell-tower spikes never pull a track off course.
2. **Shared Library / foreign iPhone rejection:**
   - **Against Home Assistant:** If bracketing HA points stayed within `2 km` of each other over up to 24 hours, and an `iphone_anchor` falls `> 2 km` away from both HA endpoints, that iPhone photo is rejected as a foreign device (for example, another person's phone in iCloud Shared Library).
   - **Without Home Assistant (historical trips):** Consecutive iPhone photos within 5 min / 500 m are grouped into mini-clusters. If a cluster requires an impossible teleport (`> 120 mph` on either leg, or `> 85 mph` round-trip while the surrounding clusters are `< 2 km` apart), it is rejected.

## 3. Dwell-Aware Coordinate Resolution

For each eligible camera photo at UTC timestamp `t`:

1. **Nearby iPhone photo (`≤ 5 min`):** Highest priority (`High` confidence). If bracketed by two iPhone photos within 5 min and 500 m, linearly interpolates; otherwise snaps to the closest iPhone photo.
2. **Stationary dwell (`≤ 200 m` between bracketing anchors):**
   - If backed by at least one Home Assistant point, allows up to **24 hours** (`1440 min`), because the HA iOS Companion App wakes and reports on Significant Location Change when you leave.
   - If backed only by iPhone photos (no HA data), stays conservative at **3 hours** (`180 min`).
   - Assigns the iPhone anchor (if present on an endpoint) or an accuracy-weighted midpoint. Never interpolates out of a dwell.
3. **Short moving segment (`≤ 15 min` between bracketing anchors):**
   - Linearly interpolates `(lat, lon)` along the segment.
   - Implied speed `< 15 mph` and gap `≤ 10 min` → **High**; driving (`15–85 mph`) or `10–15 min` → **Medium**; implausible jump (`> 85 mph`) → **Low / Ambiguous** (`auto_approve = false`).
4. **Nearest endpoint (`≤ 15 min` from one side):** Snaps to the nearby anchor (`High` if `≤ 3 min`, `Medium` if `≤ 10 min`, `Low` otherwise).
5. **Ambiguous gap (`> 15 min` and `> 200 m` displacement):** Refuses to auto-approve (`confidence = low`, `auto_approve = false`). Both the `before` and `after` stops are returned so the user can choose in the UI or drag the pin.

## 4. Timezone Drift Warnings

If camera photos lack `OffsetTimeOriginal` while GPS anchors sit at a longitude more than ~2 hours away from the Mac's local timezone — or if more than half of eligible photos come back unmatched/ambiguous — GeoSync surfaces a warning banner before you apply anything.
