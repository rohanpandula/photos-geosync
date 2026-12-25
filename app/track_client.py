from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import httpx

from . import config


async def get_tracker_health() -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            r = await client.get(f"{config.TRACKER_URL}/api/health")
            r.raise_for_status()
            data = r.json()
            data["reachable"] = True
            data["url"] = config.TRACKER_URL
            return data
    except Exception as exc:
        return {
            "reachable": False,
            "url": config.TRACKER_URL,
            "error": str(exc),
        }


async def fetch_track_points(
    start_iso: str,
    end_iso: str,
    entity_id: str | None = None,
    max_accuracy: float = 100.0,
) -> dict[str, Any]:
    """Fetch GPS points from the permanent NAS tracker, falling back to HA REST API if needed."""
    eid = entity_id or config.PRIMARY_TRACKER_ENTITY

    # 1. Primary: permanent NAS archiver
    try:
        params = {
            "entity_id": eid,
            "start": start_iso,
            "end": end_iso,
            "max_accuracy": str(max_accuracy),
        }
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get(f"{config.TRACKER_URL}/api/points", params=params)
            r.raise_for_status()
            payload = r.json()
            return {
                "source": "nas_tracker",
                "entity_id": eid,
                "count": payload.get("count", 0),
                "points": payload.get("points", []),
            }
    except Exception as nas_err:
        # 2. Fallback: Home Assistant direct history (last 10 days only)
        if not config.HA_TOKEN:
            return {
                "source": "unavailable",
                "entity_id": eid,
                "count": 0,
                "points": [],
                "error": f"NAS tracker unreachable ({nas_err}) and HA_TOKEN not set",
            }
        try:
            pts = await _fetch_from_ha_direct(eid, start_iso, end_iso, max_accuracy)
            return {
                "source": "ha_direct_fallback",
                "entity_id": eid,
                "count": len(pts),
                "points": pts,
                "warning": f"NAS tracker unreachable ({nas_err}); fell back to HA 10-day history",
            }
        except Exception as ha_err:
            return {
                "source": "unavailable",
                "entity_id": eid,
                "count": 0,
                "points": [],
                "error": f"NAS tracker ({nas_err}) and HA ({ha_err}) both failed",
            }


async def _fetch_from_ha_direct(
    entity_id: str, start_iso: str, end_iso: str, max_accuracy: float
) -> list[dict[str, Any]]:
    headers = {"Authorization": f"Bearer {config.HA_TOKEN}"}
    t0 = datetime.fromisoformat(start_iso.replace("Z", "+00:00")).astimezone(timezone.utc)
    t1 = datetime.fromisoformat(end_iso.replace("Z", "+00:00")).astimezone(timezone.utc)
    points: list[dict[str, Any]] = []
    seen: set[str] = set()

    async with httpx.AsyncClient(timeout=30.0) as client:
        cur = t0
        while cur < t1:
            nxt = min(cur + timedelta(days=1), t1)
            url = (
                f"{config.HA_URL}/api/history/period/{cur.strftime('%Y-%m-%dT%H:%M:%SZ')}"
                f"?end_time={nxt.strftime('%Y-%m-%dT%H:%M:%SZ')}"
                f"&filter_entity_id={quote(entity_id)}"
            )
            r = await client.get(url, headers=headers)
            r.raise_for_status()
            for series in r.json():
                for item in series:
                    attrs = item.get("attributes") or {}
                    lat, lon = attrs.get("latitude"), attrs.get("longitude")
                    acc = attrs.get("gps_accuracy")
                    if lat is None or lon is None:
                        continue
                    if acc is not None and float(acc) > max_accuracy:
                        continue
                    ts_raw = item.get("last_updated") or item.get("last_changed")
                    if not ts_raw or ts_raw in seen:
                        continue
                    seen.add(ts_raw)
                    dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00")).astimezone(timezone.utc)
                    points.append(
                        {
                            "entity_id": entity_id,
                            "timestamp_utc": dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                            "timestamp_epoch": dt.timestamp(),
                            "lat": float(lat),
                            "lon": float(lon),
                            "accuracy_m": float(acc) if acc is not None else None,
                            "altitude_m": float(attrs["altitude"]) if attrs.get("altitude") is not None else None,
                            "state": item.get("state", ""),
                            "source": "ha_direct",
                        }
                    )
            cur = nxt
    points.sort(key=lambda p: p["timestamp_epoch"])
    return points


async def lookup_nas_exif(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """
    Fetch real EXIF (Make, Model, LensModel, Software, OffsetTimeOriginal) from the
    icloudpd archive on Unraid without downloading cloud-only originals on Mac.
    """
    if not items:
        return {}
    payload = {
        "items": [
            {
                "id": it["id"],
                "filename": it["filename"],
                "creation_date": it.get("creation_date"),
            }
            for it in items
            if it.get("filename")
        ]
    }
    if not payload["items"]:
        return {}
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            r = await client.post(f"{config.TRACKER_URL}/api/exif/lookup", json=payload)
            r.raise_for_status()
            data = r.json()
            return data.get("results") or {}
    except Exception:
        return {}


async def write_nas_sidecars(items: list[dict[str, Any]], dry_run: bool = False) -> dict[str, Any]:
    """Write non-destructive .xmp sidecars next to matching icloudpd files on Unraid for Immich."""
    payload = {
        "items": [
            {
                "id": it["id"],
                "filename": it.get("filename") or "",
                "creation_date": it.get("creation_date"),
                "lat": it["lat"],
                "lon": it["lon"],
                "altitude": it.get("altitude"),
            }
            for it in items
            if it.get("filename")
        ],
        "dry_run": dry_run,
    }
    if not payload["items"]:
        return {"status": "ok", "written_count": 0, "skipped_count": 0, "written": [], "skipped": []}
    async with httpx.AsyncClient(timeout=60.0) as client:
        r = await client.post(f"{config.TRACKER_URL}/api/sidecars/write", json=payload)
        r.raise_for_status()
        return r.json()


async def remove_nas_sidecars(rel_paths: list[str], dry_run: bool = False) -> dict[str, Any]:
    if not rel_paths:
        return {"status": "ok", "removed_count": 0, "skipped_count": 0, "removed": [], "skipped": []}
    async with httpx.AsyncClient(timeout=60.0) as client:
        r = await client.post(
            f"{config.TRACKER_URL}/api/sidecars/remove",
            json={"sidecar_rel_paths": rel_paths, "dry_run": dry_run},
        )
        r.raise_for_status()
        return r.json()

