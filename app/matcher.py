"""
Dwell-aware GPS matching engine for Apple Photos + Home Assistant timelines.

Safety invariants:
1. Never propose overwriting an asset that already has GPS coordinates.
2. Exclude screenshots, film scanner outputs (VueScan/NegPy/SilverFast), and
   exif-less images (saved memes/downloads) by default.
3. Never linearly interpolate across stationary dwell gaps or long ambiguous gaps.
4. Filter low-accuracy GPS spikes (> max_accuracy_m).
"""

from __future__ import annotations

import bisect
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

SCANNER_SOFTWARE_RE = re.compile(
    r"(vuescan|negpy|silverfast|epson\s*scan|plustek|nikon\s*scan|hasselblad\s*flexcolor|film\s*lab)",
    re.IGNORECASE,
)

RAW_EXTENSIONS = {
    ".nef", ".nrw", ".arw", ".srf", ".sr2", ".raf", ".cr2", ".cr3", ".crw",
    ".orf", ".rw2", ".pef", ".srw", ".iiq", ".3fr", ".fff", ".x3f", ".dng",
}

DEDICATED_CAMERA_MAKES = {
    "nikon", "sony", "fujifilm", "canon", "leica", "ricoh", "pentax",
    "olympus", "om digital", "panasonic", "lumix", "hasselblad", "sigma",
    "phase one", "mamiya", "kodak", "minolta", "contax", "zeiss",
}


@dataclass(frozen=True)
class Anchor:
    epoch: float
    timestamp_utc: str
    lat: float
    lon: float
    altitude: float | None
    accuracy_m: float | None
    kind: str  # "iphone_photo" | "ha_gps"
    label: str  # filename or entity_id


@dataclass
class MatchConfig:
    iphone_window_min: float = 5.0
    dwell_radius_m: float = 200.0
    max_ha_dwell_gap_min: float = 1440.0       # iOS HA app wakes on exit -> 24h stationary dwell is valid
    max_photo_only_dwell_gap_min: float = 180.0 # Without HA, long gap between two photos at same spot is less certain
    max_interp_gap_min: float = 15.0
    nearest_max_min: float = 15.0
    max_accuracy_m: float = 100.0
    max_plausible_speed_mph: float = 85.0
    outlier_ha_disagree_m: float = 2000.0      # Reject foreign/Shared Library iPhone photos >2km from HA track
    outlier_teleport_mph: float = 120.0        # Reject impossible teleport spikes even without HA
    include_videos: bool = False
    include_untagged_iphone: bool = False


def parse_iso_epoch(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).timestamp()
    except ValueError:
        return None


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _is_apple_camera(asset: dict[str, Any]) -> bool:
    exif = asset.get("exif") or {}
    make = (exif.get("make") or "").lower()
    model = (exif.get("model") or "").lower()
    fname = (asset.get("filename") or "").upper()
    if "apple" in make or "iphone" in model or "ipad" in model:
        return True
    # Fallback when original is cloud-only (no local EXIF)
    if not make and not model and fname.startswith("IMG_") and fname.endswith((".HEIC", ".MOV", ".DNG")):
        return True
    return False


def _is_dedicated_camera(asset: dict[str, Any]) -> bool:
    exif = asset.get("exif") or {}
    make = (exif.get("make") or "").lower()
    model = (exif.get("model") or "").lower()
    fname = (asset.get("filename") or "").lower()
    if _is_apple_camera(asset):
        return False
    if any(k in make or k in model for k in DEDICATED_CAMERA_MAKES):
        return True
    # Any non-Apple camera with both Make and Model in EXIF
    if make and model:
        return True
    # Cloud-only fallback: known camera RAW extensions or Nikon/Sony/Fuji prefixes
    ext = "." + fname.rsplit(".", 1)[-1] if "." in fname else ""
    if ext in RAW_EXTENSIONS:
        return True
    if not make and not model and re.match(r"^(dsc[f_]?|_dsc|r\d{4}|l\d{6}|p\d{6}|img_\d{4}\.(cr|nef))", fname):
        return True
    return False


def classify_asset(asset: dict[str, Any], cfg: MatchConfig) -> tuple[str, str]:
    """Return (category, reason). Only 'eligible' assets get matched."""
    if asset.get("location") is not None:
        if _is_apple_camera(asset):
            return ("iphone_anchor", "iPhone/Apple photo with GPS")
        return ("already_tagged", "Already has GPS coordinates")

    if not asset.get("can_edit_properties", True):
        return ("excluded", "Asset is read-only (shared album or synced)")

    if asset.get("is_screenshot"):
        return ("excluded", "Screenshot")

    exif = asset.get("exif") or {}
    software = exif.get("software") or ""
    if software and SCANNER_SOFTWARE_RE.search(software):
        return ("excluded", f"Film/flatbed scan ({software})")

    if asset.get("media_type") == "video":
        if cfg.include_videos and not _is_apple_camera(asset):
            return ("eligible", "Camera video (manual review recommended)")
        return ("excluded", "Video (excluded by default)")

    if _is_apple_camera(asset):
        if cfg.include_untagged_iphone:
            return ("eligible", "Untagged iPhone photo")
        return ("excluded", "Untagged Apple device image")

    if _is_dedicated_camera(asset):
        camera_name = " ".join(filter(None, [exif.get("make"), exif.get("model")])) or "Camera (cloud-only)"
        return ("eligible", camera_name)

    return ("excluded", "No camera EXIF (downloaded/saved image)")


def _filter_iphone_outliers(
    iphone_anchors: list[Anchor],
    ha_anchors: list[Anchor],
    cfg: MatchConfig,
) -> tuple[list[Anchor], list[dict[str, Any]]]:
    """
    Reject rogue iPhone anchors (e.g., another person's photo in iCloud Shared Library or
    a photo received via Messages taken miles away at the same time).
    """
    if not iphone_anchors:
        return [], []

    ha_epochs = [a.epoch for a in ha_anchors]
    kept: list[Anchor] = []
    rejected: list[dict[str, Any]] = []

    # Pass 1: Cross-check against HA continuous ground-truth track when available
    pass1_kept: list[Anchor] = []
    for ip in iphone_anchors:
        is_outlier = False
        reason = ""
        if ha_anchors:
            hb, ha = _bracketing(ha_anchors, ha_epochs, ip.epoch)
            if hb is not None and ha is not None:
                ha_gap_min = (ha.epoch - hb.epoch) / 60.0
                ha_move_m = haversine_m(hb.lat, hb.lon, ha.lat, ha.lon)
                d_b = haversine_m(ip.lat, ip.lon, hb.lat, hb.lon)
                d_a = haversine_m(ip.lat, ip.lon, ha.lat, ha.lon)
                # If HA stayed within the same local area (<= 2km, e.g. hotel + leaving driveway) across up to 24h,
                # and this iPhone photo is > 2km away from BOTH HA endpoints -> foreign/Shared Library photo!
                if (
                    ha_move_m <= cfg.outlier_ha_disagree_m
                    and ha_gap_min <= cfg.max_ha_dwell_gap_min
                    and min(d_b, d_a) > cfg.outlier_ha_disagree_m
                ):
                    is_outlier = True
                    reason = (
                        f"Disagrees with HA track by {min(d_b, d_a)/1000:.1f} km "
                        f"(HA moved only {ha_move_m:.0f} m; likely Shared Library / other device)"
                    )
                elif ha_gap_min <= 60.0:
                    dt_b_hr = max((ip.epoch - hb.epoch) / 3600.0, 1.0 / 60.0)
                    dt_a_hr = max((ha.epoch - ip.epoch) / 3600.0, 1.0 / 60.0)
                    spd_b = (d_b / 1609.344) / dt_b_hr
                    spd_a = (d_a / 1609.344) / dt_a_hr
                    if min(d_b, d_a) > cfg.outlier_ha_disagree_m and max(spd_b, spd_a) > cfg.outlier_teleport_mph:
                        is_outlier = True
                        reason = f"Impossible jump vs HA track ({min(d_b, d_a)/1000:.1f} km away, {max(spd_b, spd_a):.0f} mph)"
        if is_outlier:
            rejected.append(
                {
                    "label": ip.label,
                    "timestamp_utc": ip.timestamp_utc,
                    "lat": round(ip.lat, 6),
                    "lon": round(ip.lon, 6),
                    "reason": reason,
                }
            )
        else:
            pass1_kept.append(ip)

    # Pass 2: Even without HA, reject isolated teleport spikes between surrounding iPhone photos
    # Group consecutive iPhone photos within 5 min & 500m into mini-clusters so bursts like IMG_6133..6138 get caught together
    clusters: list[list[Anchor]] = []
    for ip in pass1_kept:
        if (
            clusters
            and (ip.epoch - clusters[-1][-1].epoch) <= 300.0
            and haversine_m(ip.lat, ip.lon, clusters[-1][-1].lat, clusters[-1][-1].lon) <= 500.0
        ):
            clusters[-1].append(ip)
        else:
            clusters.append([ip])

    for idx, cl in enumerate(clusters):
        if 0 < idx < len(clusters) - 1:
            prev_a = clusters[idx - 1][-1]
            next_a = clusters[idx + 1][0]
            cur_first, cur_last = cl[0], cl[-1]
            # Check if prev & next are consistent with each other, while cur requires teleporting away & back
            prev_next_dist = haversine_m(prev_a.lat, prev_a.lon, next_a.lat, next_a.lon)
            prev_next_hr = max((next_a.epoch - prev_a.epoch) / 3600.0, 1.0 / 60.0)
            prev_next_mph = (prev_next_dist / 1609.344) / prev_next_hr

            d_in = haversine_m(prev_a.lat, prev_a.lon, cur_first.lat, cur_first.lon)
            d_out = haversine_m(cur_last.lat, cur_last.lon, next_a.lat, next_a.lon)
            dt_in_hr = max((cur_first.epoch - prev_a.epoch) / 3600.0, 1.0 / 60.0)
            dt_out_hr = max((next_a.epoch - cur_last.epoch) / 3600.0, 1.0 / 60.0)
            spd_in = (d_in / 1609.344) / dt_in_hr
            spd_out = (d_out / 1609.344) / dt_out_hr

            roundtrip_hr = max((next_a.epoch - prev_a.epoch) / 3600.0, 1.0 / 60.0)
            roundtrip_mph = ((d_in + d_out) / 1609.344) / roundtrip_hr

            if (
                prev_next_mph < cfg.max_plausible_speed_mph
                and d_in > cfg.outlier_ha_disagree_m
                and d_out > cfg.outlier_ha_disagree_m
                and (
                    max(spd_in, spd_out) > cfg.outlier_teleport_mph
                    or (prev_next_dist < cfg.outlier_ha_disagree_m and roundtrip_mph > cfg.max_plausible_speed_mph)
                )
            ):
                for ip in cl:
                    rejected.append(
                        {
                            "label": ip.label,
                            "timestamp_utc": ip.timestamp_utc,
                            "lat": round(ip.lat, 6),
                            "lon": round(ip.lon, 6),
                            "reason": f"Teleport spike ({d_in/1000:.1f} km jump at {spd_in:.0f} mph then back at {spd_out:.0f} mph — likely Shared Library photo)",
                        }
                    )
                continue
        kept.extend(cl)

    return kept, rejected


def build_anchors(
    assets: list[dict[str, Any]],
    ha_points: list[dict[str, Any]],
    cfg: MatchConfig,
) -> tuple[list[Anchor], list[Anchor], list[dict[str, Any]]]:
    """Build sorted (iphone_anchors, combined_anchors, rejected_outliers)."""
    iphone_raw: list[Anchor] = []
    for a in assets:
        loc = a.get("location")
        if not loc or not _is_apple_camera(a):
            continue
        epoch = parse_iso_epoch(a.get("creation_date"))
        if epoch is None:
            continue
        lat, lon = float(loc["lat"]), float(loc["lon"])
        if lat == 0.0 and lon == 0.0:
            continue
        iphone_raw.append(
            Anchor(
                epoch=epoch,
                timestamp_utc=a["creation_date"],
                lat=lat,
                lon=lon,
                altitude=loc.get("altitude"),
                accuracy_m=loc.get("horizontal_accuracy"),
                kind="iphone_photo",
                label=a.get("filename") or a["id"][:12],
            )
        )

    ha_anchors: list[Anchor] = []
    for p in ha_points:
        acc = p.get("accuracy_m")
        if acc is not None and float(acc) > cfg.max_accuracy_m:
            continue
        epoch = p.get("timestamp_epoch")
        if epoch is None:
            epoch = parse_iso_epoch(p.get("timestamp_utc"))
        if epoch is None:
            continue
        lat, lon = float(p["lat"]), float(p["lon"])
        if lat == 0.0 and lon == 0.0:
            continue
        ha_anchors.append(
            Anchor(
                epoch=float(epoch),
                timestamp_utc=p["timestamp_utc"],
                lat=lat,
                lon=lon,
                altitude=p.get("altitude_m"),
                accuracy_m=float(acc) if acc is not None else None,
                kind="ha_gps",
                label=p.get("entity_id") or "ha_gps",
            )
        )

    iphone_raw.sort(key=lambda x: x.epoch)
    ha_anchors.sort(key=lambda x: x.epoch)
    iphone_anchors, rejected_outliers = _filter_iphone_outliers(iphone_raw, ha_anchors, cfg)
    combined = sorted(iphone_anchors + ha_anchors, key=lambda x: x.epoch)
    return iphone_anchors, combined, rejected_outliers


def _bracketing(anchors: list[Anchor], epochs: list[float], t: float) -> tuple[Anchor | None, Anchor | None]:
    if not anchors:
        return None, None
    idx = bisect.bisect_left(epochs, t)
    before = anchors[idx - 1] if idx > 0 else None
    after = anchors[idx] if idx < len(anchors) else None
    # Handle exact timestamp match
    if after is not None and after.epoch == t:
        return after, after
    return before, after


def _anchor_dict(a: Anchor | None, photo_epoch: float) -> dict[str, Any] | None:
    if a is None:
        return None
    return {
        "lat": round(a.lat, 7),
        "lon": round(a.lon, 7),
        "timestamp_utc": a.timestamp_utc,
        "kind": a.kind,
        "label": a.label,
        "accuracy_m": a.accuracy_m,
        "delta_min": round((photo_epoch - a.epoch) / 60.0, 2),
    }


def match_single_photo(
    photo_epoch: float,
    iphone_anchors: list[Anchor],
    iphone_epochs: list[float],
    combined_anchors: list[Anchor],
    combined_epochs: list[float],
    cfg: MatchConfig,
) -> dict[str, Any]:
    # 1. Priority: Nearby iPhone photo within ±iphone_window_min
    ib, ia = _bracketing(iphone_anchors, iphone_epochs, photo_epoch)
    best_iphone: Anchor | None = None
    best_iphone_dt = float("inf")
    for cand in (ib, ia):
        if cand is not None:
            dt = abs(photo_epoch - cand.epoch) / 60.0
            if dt < best_iphone_dt:
                best_iphone_dt = dt
                best_iphone = cand

    if best_iphone is not None and best_iphone_dt <= cfg.iphone_window_min:
        # If bracketed tightly by two iPhone photos (< 5 min apart & < 500m), interpolate
        if ib is not None and ia is not None and ib is not ia:
            gap_min = (ia.epoch - ib.epoch) / 60.0
            dist_m = haversine_m(ib.lat, ib.lon, ia.lat, ia.lon)
            if gap_min <= cfg.iphone_window_min and dist_m <= 500.0 and gap_min > 0:
                frac = (photo_epoch - ib.epoch) / (ia.epoch - ib.epoch)
                lat = ib.lat + (ia.lat - ib.lat) * frac
                lon = ib.lon + (ia.lon - ib.lon) * frac
                return {
                    "status": "matched",
                    "confidence": "high",
                    "auto_approve": True,
                    "source": "iphone_photo",
                    "lat": round(lat, 7),
                    "lon": round(lon, 7),
                    "altitude": best_iphone.altitude,
                    "delta_min": round(best_iphone_dt, 2),
                    "gap_min": round(gap_min, 2),
                    "displacement_m": round(dist_m, 1),
                    "reason": f"Bracketed by iPhone photos ({gap_min:.1f} min apart, {dist_m:.0f} m)",
                    "before": _anchor_dict(ib, photo_epoch),
                    "after": _anchor_dict(ia, photo_epoch),
                }
        return {
            "status": "matched",
            "confidence": "high",
            "auto_approve": True,
            "source": "iphone_photo",
            "lat": round(best_iphone.lat, 7),
            "lon": round(best_iphone.lon, 7),
            "altitude": best_iphone.altitude,
            "delta_min": round(best_iphone_dt, 2),
            "gap_min": None,
            "displacement_m": 0.0,
            "reason": f"Matched iPhone photo '{best_iphone.label}' ({best_iphone_dt:.1f} min away)",
            "before": _anchor_dict(ib, photo_epoch),
            "after": _anchor_dict(ia, photo_epoch),
        }

    # 2. Combined timeline (iPhone photos + HA GPS)
    before, after = _bracketing(combined_anchors, combined_epochs, photo_epoch)
    if before is None and after is None:
        return {
            "status": "unmatched",
            "confidence": "none",
            "auto_approve": False,
            "source": "none",
            "lat": None,
            "lon": None,
            "altitude": None,
            "delta_min": None,
            "gap_min": None,
            "displacement_m": None,
            "reason": "No GPS anchors available in this date range",
            "before": None,
            "after": None,
        }

    if before is not None and after is not None:
        if before is after:
            return {
                "status": "matched",
                "confidence": "high",
                "auto_approve": True,
                "source": before.kind,
                "lat": round(before.lat, 7),
                "lon": round(before.lon, 7),
                "altitude": before.altitude,
                "delta_min": 0.0,
                "gap_min": 0.0,
                "displacement_m": 0.0,
                "reason": f"Exact timestamp match ({before.kind})",
                "before": _anchor_dict(before, photo_epoch),
                "after": _anchor_dict(after, photo_epoch),
            }

        gap_min = (after.epoch - before.epoch) / 60.0
        dt_before = (photo_epoch - before.epoch) / 60.0
        dt_after = (after.epoch - photo_epoch) / 60.0
        nearest_dt = min(dt_before, dt_after)
        nearest_anchor = before if dt_before <= dt_after else after
        dist_m = haversine_m(before.lat, before.lon, after.lat, after.lon)

        # Case A: Stationary dwell (before & after within dwell_radius_m)
        # If backed by HA background tracking, iOS CoreLocation wakes on exit so up to 24h stationary dwell is valid.
        # If photo-only (no HA), stay conservative (default 3h).
        has_ha_endpoint = (before.kind == "ha_gps") or (after.kind == "ha_gps")
        max_dwell = cfg.max_ha_dwell_gap_min if has_ha_endpoint else cfg.max_photo_only_dwell_gap_min
        if dist_m <= cfg.dwell_radius_m and gap_min <= max_dwell:
            # Prefer iPhone anchor if one endpoint is an iPhone photo; otherwise weight by accuracy
            if before.kind == "iphone_photo" and after.kind != "iphone_photo":
                lat, lon, alt = before.lat, before.lon, before.altitude
            elif after.kind == "iphone_photo" and before.kind != "iphone_photo":
                lat, lon, alt = after.lat, after.lon, after.altitude
            else:
                wb = 1.0 / max(before.accuracy_m or 10.0, 2.0)
                wa = 1.0 / max(after.accuracy_m or 10.0, 2.0)
                lat = (before.lat * wb + after.lat * wa) / (wb + wa)
                lon = (before.lon * wb + after.lon * wa) / (wb + wa)
                alt = nearest_anchor.altitude

            conf = "high" if (has_ha_endpoint or gap_min <= 120.0 or nearest_dt <= 30.0) else "medium"
            return {
                "status": "matched",
                "confidence": conf,
                "auto_approve": conf == "high",
                "source": "stationary_dwell",
                "lat": round(lat, 7),
                "lon": round(lon, 7),
                "altitude": alt,
                "delta_min": round(nearest_dt, 2),
                "gap_min": round(gap_min, 2),
                "displacement_m": round(dist_m, 1),
                "reason": f"Stationary dwell ({dist_m:.0f} m drift over {gap_min:.0f} min)",
                "before": _anchor_dict(before, photo_epoch),
                "after": _anchor_dict(after, photo_epoch),
            }

        # Case B: Short moving segment -> linear interpolation
        if gap_min <= cfg.max_interp_gap_min and gap_min > 0:
            frac = (photo_epoch - before.epoch) / (after.epoch - before.epoch)
            lat = before.lat + (after.lat - before.lat) * frac
            lon = before.lon + (after.lon - before.lon) * frac
            alt = None
            if before.altitude is not None and after.altitude is not None:
                alt = before.altitude + (after.altitude - before.altitude) * frac
            speed_mph = (dist_m / 1609.344) / (gap_min / 60.0)

            if speed_mph > cfg.max_plausible_speed_mph:
                return {
                    "status": "ambiguous",
                    "confidence": "low",
                    "auto_approve": False,
                    "source": "gps_jump_warning",
                    "lat": round(nearest_anchor.lat, 7),
                    "lon": round(nearest_anchor.lon, 7),
                    "altitude": nearest_anchor.altitude,
                    "delta_min": round(nearest_dt, 2),
                    "gap_min": round(gap_min, 2),
                    "displacement_m": round(dist_m, 1),
                    "reason": f"Implausible jump ({speed_mph:.0f} mph over {gap_min:.1f} min) — manual review required",
                    "before": _anchor_dict(before, photo_epoch),
                    "after": _anchor_dict(after, photo_epoch),
                }

            conf = "high" if (gap_min <= 10.0 and speed_mph < 15.0) else "medium"
            return {
                "status": "matched",
                "confidence": conf,
                "auto_approve": conf == "high",
                "source": "track_interpolated",
                "lat": round(lat, 7),
                "lon": round(lon, 7),
                "altitude": alt,
                "delta_min": round(nearest_dt, 2),
                "gap_min": round(gap_min, 2),
                "displacement_m": round(dist_m, 1),
                "reason": f"Interpolated along track ({gap_min:.1f} min gap, ~{speed_mph:.0f} mph)",
                "before": _anchor_dict(before, photo_epoch),
                "after": _anchor_dict(after, photo_epoch),
            }

        # Case C: Close to one endpoint even though the full gap is larger
        if nearest_dt <= cfg.nearest_max_min:
            conf = "high" if nearest_dt <= 3.0 else ("medium" if nearest_dt <= 10.0 else "low")
            return {
                "status": "matched",
                "confidence": conf,
                "auto_approve": conf == "high",
                "source": "nearest_anchor",
                "lat": round(nearest_anchor.lat, 7),
                "lon": round(nearest_anchor.lon, 7),
                "altitude": nearest_anchor.altitude,
                "delta_min": round(nearest_dt, 2),
                "gap_min": round(gap_min, 2),
                "displacement_m": round(dist_m, 1),
                "reason": f"Near {nearest_anchor.kind} anchor ({nearest_dt:.1f} min away; full gap {gap_min:.0f} min / {dist_m:.0f} m)",
                "before": _anchor_dict(before, photo_epoch),
                "after": _anchor_dict(after, photo_epoch),
            }

        # Case D: Ambiguous gap (>15 min and >150m apart and not near either endpoint) — DO NOT GUESS!
        return {
            "status": "ambiguous",
            "confidence": "low",
            "auto_approve": False,
            "source": "ambiguous_gap",
            "lat": round(nearest_anchor.lat, 7),
            "lon": round(nearest_anchor.lon, 7),
            "altitude": nearest_anchor.altitude,
            "delta_min": round(nearest_dt, 2),
            "gap_min": round(gap_min, 2),
            "displacement_m": round(dist_m, 1),
            "reason": f"Ambiguous gap ({gap_min:.0f} min, moved {dist_m/1000:.2f} km) — pick before/after stop manually",
            "before": _anchor_dict(before, photo_epoch),
            "after": _anchor_dict(after, photo_epoch),
        }

    # Only one side exists (start or end of recorded track)
    only = before or after
    assert only is not None
    dt = abs(photo_epoch - only.epoch) / 60.0
    if dt <= cfg.nearest_max_min:
        conf = "medium" if dt <= 10.0 else "low"
        return {
            "status": "matched",
            "confidence": conf,
            "auto_approve": False,
            "source": "nearest_anchor",
            "lat": round(only.lat, 7),
            "lon": round(only.lon, 7),
            "altitude": only.altitude,
            "delta_min": round(dt, 2),
            "gap_min": None,
            "displacement_m": None,
            "reason": f"Single-sided nearest anchor ({dt:.1f} min from {only.kind})",
            "before": _anchor_dict(before, photo_epoch),
            "after": _anchor_dict(after, photo_epoch),
        }

    return {
        "status": "unmatched",
        "confidence": "none",
        "auto_approve": False,
        "source": "none",
        "lat": None,
        "lon": None,
        "altitude": None,
        "delta_min": round(dt, 2),
        "gap_min": None,
        "displacement_m": None,
        "reason": f"Nearest GPS anchor is {dt:.0f} min away (exceeds {cfg.nearest_max_min:.0f} min threshold)",
        "before": _anchor_dict(before, photo_epoch),
        "after": _anchor_dict(after, photo_epoch),
    }


def detect_timezone_warnings(
    eligible_items: list[dict[str, Any]],
    anchors: list[Anchor],
) -> list[str]:
    warnings: list[str] = []
    if not eligible_items or not anchors:
        return warnings

    missing_offset = [
        item for item in eligible_items
        if item.get("exif") and not (item["exif"].get("offset_time_original"))
    ]
    if missing_offset:
        # Check if anchors span longitudes far from current local timezone
        lons = [a.lon for a in anchors]
        avg_lon = sum(lons) / len(lons)
        approx_tz_hours = round(avg_lon / 15.0)
        local_offset_hours = round(
            (datetime.now().astimezone().utcoffset() or datetime.now(timezone.utc).utcoffset()).total_seconds() / 3600
        )
        if abs(approx_tz_hours - local_offset_hours) >= 2:
            warnings.append(
                f"{len(missing_offset)} camera photo(s) lack EXIF OffsetTimeOriginal while GPS anchors "
                f"are near UTC{approx_tz_hours:+d} (Mac local timezone is UTC{local_offset_hours:+d}). "
                f"Double-check camera timestamps before applying!"
            )

    unmatched_count = sum(1 for x in eligible_items if x["match"]["status"] in ("unmatched", "ambiguous"))
    if len(eligible_items) >= 5 and unmatched_count / len(eligible_items) > 0.5:
        warnings.append(
            f"{unmatched_count}/{len(eligible_items)} eligible photos were unmatched or ambiguous. "
            f"Verify camera clock / timezone alignment against iPhone photos."
        )
    return warnings


def run_matching(
    assets: list[dict[str, Any]],
    ha_points: list[dict[str, Any]],
    cfg: MatchConfig | None = None,
) -> dict[str, Any]:
    cfg = cfg or MatchConfig()
    iphone_anchors, combined_anchors, rejected_outliers = build_anchors(assets, ha_points, cfg)
    iphone_epochs = [a.epoch for a in iphone_anchors]
    combined_epochs = [a.epoch for a in combined_anchors]

    proposals: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    already_tagged_count = 0

    for asset in assets:
        cat, cat_reason = classify_asset(asset, cfg)
        if cat in ("iphone_anchor", "already_tagged"):
            already_tagged_count += 1
            continue
        if cat == "excluded":
            excluded.append(
                {
                    "id": asset["id"],
                    "filename": asset.get("filename"),
                    "creation_date": asset.get("creation_date"),
                    "media_type": asset.get("media_type"),
                    "reason": cat_reason,
                }
            )
            continue

        epoch = parse_iso_epoch(asset.get("creation_date"))
        if epoch is None:
            excluded.append(
                {
                    "id": asset["id"],
                    "filename": asset.get("filename"),
                    "creation_date": None,
                    "media_type": asset.get("media_type"),
                    "reason": "Missing creation date",
                }
            )
            continue

        match = match_single_photo(
            epoch,
            iphone_anchors,
            iphone_epochs,
            combined_anchors,
            combined_epochs,
            cfg,
        )
        exif = asset.get("exif") or {}
        camera_label = " ".join(filter(None, [exif.get("make"), exif.get("model")])) or cat_reason
        proposals.append(
            {
                "id": asset["id"],
                "filename": asset.get("filename") or asset["id"][:12],
                "creation_date": asset.get("creation_date"),
                "camera": camera_label,
                "lens": exif.get("lens_model"),
                "media_type": asset.get("media_type"),
                "pixel_width": asset.get("pixel_width"),
                "pixel_height": asset.get("pixel_height"),
                "exif": exif,
                "exif_source": asset.get("exif_source"),
                "match": match,
            }
        )

    warnings = detect_timezone_warnings(proposals, combined_anchors)
    if rejected_outliers:
        sample = ", ".join(o["label"] for o in rejected_outliers[:4])
        more = f" (+{len(rejected_outliers) - 4} more)" if len(rejected_outliers) > 4 else ""
        warnings.append(
            f"Filtered {len(rejected_outliers)} rogue iPhone anchor(s) that disagreed with your GPS track "
            f"(likely Shared Library / other device): {sample}{more}."
        )

    summary = {
        "total_scanned": len(assets),
        "already_tagged": already_tagged_count,
        "iphone_anchors": len(iphone_anchors),
        "ha_anchors": len(combined_anchors) - len(iphone_anchors),
        "rejected_anchor_outliers": len(rejected_outliers),
        "eligible_untagged": len(proposals),
        "excluded": len(excluded),
        "high_confidence": sum(1 for p in proposals if p["match"]["confidence"] == "high"),
        "medium_confidence": sum(1 for p in proposals if p["match"]["confidence"] == "medium"),
        "low_or_ambiguous": sum(1 for p in proposals if p["match"]["confidence"] == "low"),
        "unmatched": sum(1 for p in proposals if p["match"]["status"] == "unmatched"),
    }

    return {
        "summary": summary,
        "warnings": warnings,
        "rejected_outliers": rejected_outliers,
        "proposals": proposals,
        "excluded": excluded,
        "track": [
            {
                "timestamp_utc": a.timestamp_utc,
                "lat": round(a.lat, 7),
                "lon": round(a.lon, 7),
                "kind": a.kind,
                "label": a.label,
                "accuracy_m": a.accuracy_m,
            }
            for a in combined_anchors
        ],
    }
