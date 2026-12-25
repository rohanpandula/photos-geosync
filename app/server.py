from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import bridge_client, config, matcher, track_client

STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(title="GeoSync for Apple Photos", version="1.0.0")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# In-memory cache of the most recent scan+match result for instant UI reload
_last_scan_result: dict[str, Any] | None = None


class ScanRequest(BaseModel):
    days: float = Field(default=5.0, ge=0.25, le=3650.0)
    start_iso: str | None = None
    end_iso: str | None = None
    skip_exif: bool = False
    include_videos: bool = False
    include_untagged_iphone: bool = False
    include_all_bursts: bool = False
    iphone_window_min: float = Field(default=5.0, ge=0.5, le=60.0)
    dwell_radius_m: float = Field(default=200.0, ge=20.0, le=1000.0)
    max_ha_dwell_gap_min: float = Field(default=1440.0, ge=15.0, le=2880.0)
    max_interp_gap_min: float = Field(default=15.0, ge=1.0, le=120.0)
    nearest_max_min: float = Field(default=15.0, ge=1.0, le=120.0)
    max_accuracy_m: float = Field(default=100.0, ge=10.0, le=500.0)


class ApplyItem(BaseModel):
    id: str
    lat: float = Field(..., ge=-90.0, le=90.0)
    lon: float = Field(..., ge=-180.0, le=180.0)
    altitude: float | None = None
    filename: str | None = None
    creation_date: str | None = None
    source: str | None = None
    confidence: str | None = None


class ApplyRequest(BaseModel):
    items: list[ApplyItem]
    batch_size: int = Field(default=25, ge=1, le=50)
    dry_run: bool = False
    write_xmp_sidecars: bool = False


class RollbackRequest(BaseModel):
    batch_id: str
    dry_run: bool = False


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/api/status")
async def get_status() -> dict[str, Any]:
    tracker_health = await track_client.get_tracker_health()
    try:
        auth = await bridge_client.check_auth()
    except Exception as exc:
        auth = {"status": "error", "authorization": "unavailable", "authorized": "false", "error": str(exc)}

    key_qs = f"?key={config.CARTO_API_KEY}" if config.CARTO_API_KEY else ""
    return {
        "tracker": tracker_health,
        "photos_bridge": {
            "built": config.BRIDGE_BIN_PATH.exists(),
            "app_path": str(config.BRIDGE_APP_PATH),
            "authorization": auth.get("authorization", "unknown"),
            "authorized": str(auth.get("authorized", "false")).lower() == "true",
            "error": auth.get("error"),
        },
        "map_tiles": {
            "voyager": f"https://basemaps.cartocdn.com/rastertiles/voyager/{{z}}/{{x}}/{{y}}@2x.png{key_qs}",
            "dark": f"https://basemaps.cartocdn.com/dark_all/{{z}}/{{x}}/{{y}}@2x.png{key_qs}",
            "has_api_key": bool(config.CARTO_API_KEY),
        },
        "rollbacks": bridge_client.list_rollback_batches(),
        "has_cached_scan": _last_scan_result is not None,
    }


@app.post("/api/auth/prompt")
def prompt_photos_auth() -> dict[str, Any]:
    try:
        return bridge_client.trigger_auth_prompt()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/track")
async def preview_track(
    days: float = Query(default=5.0, ge=0.25, le=3650.0),
    start_iso: str | None = Query(default=None),
    end_iso: str | None = Query(default=None),
    max_accuracy: float = Query(default=100.0, ge=10.0, le=500.0),
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    end_dt = (
        datetime.fromisoformat(end_iso.replace("Z", "+00:00")).astimezone(timezone.utc)
        if end_iso
        else now
    )
    start_dt = (
        datetime.fromisoformat(start_iso.replace("Z", "+00:00")).astimezone(timezone.utc)
        if start_iso
        else end_dt - timedelta(days=days)
    )
    return await track_client.fetch_track_points(
        start_iso=start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        end_iso=end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        max_accuracy=max_accuracy,
    )


@app.post("/api/scan")
async def run_scan(req: ScanRequest) -> dict[str, Any]:
    global _last_scan_result

    try:
        scan_data = await bridge_client.scan_photos(
            days=None if req.start_iso else req.days,
            start_iso=req.start_iso,
            end_iso=req.end_iso,
            skip_exif=req.skip_exif,
            include_all_bursts=req.include_all_bursts,
        )
    except bridge_client.BridgeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # Enrich cloud-only Mac assets with real EXIF from icloudpd on Unraid (zero Mac downloads!)
    assets = scan_data["assets"]
    cloud_only = [a for a in assets if a.get("exif") is None and a.get("filename")]
    nas_exif_enriched = 0
    if cloud_only and not req.skip_exif:
        nas_exif_map = await track_client.lookup_nas_exif(cloud_only)
        for a in assets:
            found = nas_exif_map.get(a["id"])
            if found:
                a["exif"] = found
                a["exif_source"] = "nas_icloudpd"
                nas_exif_enriched += 1

    # Pad track query by ±4 hours so dwell gaps near window boundaries are covered
    start_dt = datetime.fromisoformat(scan_data["start_utc"].replace("Z", "+00:00")) - timedelta(hours=4)
    end_dt = datetime.fromisoformat(scan_data["end_utc"].replace("Z", "+00:00")) + timedelta(hours=4)

    track_res = await track_client.fetch_track_points(
        start_iso=start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        end_iso=end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        max_accuracy=req.max_accuracy_m,
    )

    cfg = matcher.MatchConfig(
        iphone_window_min=req.iphone_window_min,
        dwell_radius_m=req.dwell_radius_m,
        max_ha_dwell_gap_min=req.max_ha_dwell_gap_min,
        max_interp_gap_min=req.max_interp_gap_min,
        nearest_max_min=req.nearest_max_min,
        max_accuracy_m=req.max_accuracy_m,
        include_videos=req.include_videos,
        include_untagged_iphone=req.include_untagged_iphone,
    )

    result = matcher.run_matching(assets, track_res["points"], cfg)
    result["scan_window"] = {
        "start_utc": scan_data["start_utc"],
        "end_utc": scan_data["end_utc"],
        "track_source": track_res.get("source"),
        "track_warning": track_res.get("warning"),
        "nas_exif_enriched": nas_exif_enriched,
    }
    _last_scan_result = result
    return result


@app.get("/api/scan/last")
def get_last_scan() -> dict[str, Any]:
    if _last_scan_result is None:
        return {"has_scan": False}
    return {"has_scan": True, **_last_scan_result}


@app.get("/api/thumb")
async def get_thumb(id: str = Query(...), size: int = Query(default=320, ge=64, le=800)) -> FileResponse:
    try:
        path = await bridge_client.get_thumbnail_path(id, size=size)
        return FileResponse(path, media_type="image/jpeg")
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/apply")
async def apply_locations(req: ApplyRequest) -> dict[str, Any]:
    import json

    if not req.items:
        raise HTTPException(status_code=400, detail="No items selected to apply.")
    item_dicts = [item.model_dump() for item in req.items]
    by_id = {d["id"]: d for d in item_dicts}

    try:
        res = await bridge_client.apply_plan(
            items=item_dicts,
            batch_size=req.batch_size,
            dry_run=req.dry_run,
        )
    except bridge_client.BridgeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # Optionally write non-destructive .xmp sidecars on Unraid for Immich (only for items actually applied)
    sidecar_res: dict[str, Any] | None = None
    if req.write_xmp_sidecars and res.get("applied"):
        sidecar_items = []
        for rec in res["applied"]:
            orig_req = by_id.get(rec["id"], {})
            sidecar_items.append(
                {
                    "id": rec["id"],
                    "filename": rec.get("filename") or orig_req.get("filename"),
                    "creation_date": orig_req.get("creation_date"),
                    "lat": rec["applied_lat"],
                    "lon": rec["applied_lon"],
                    "altitude": rec.get("applied_altitude"),
                }
            )
        try:
            sidecar_res = await track_client.write_nas_sidecars(sidecar_items, dry_run=req.dry_run)
            # Persist created sidecar paths into the batch rollback JSON so Rollback cleans them up too
            if not req.dry_run and sidecar_res.get("written"):
                batch_file = config.ROLLBACK_DIR / f"{res['batch_id']}.json"
                if batch_file.exists():
                    audit = json.loads(batch_file.read_text())
                    audit["xmp_sidecars"] = [w["sidecar_rel_path"] for w in sidecar_res["written"]]
                    batch_file.write_text(json.dumps(audit, indent=2, sort_keys=True))
        except Exception as exc:
            sidecar_res = {"status": "error", "error": str(exc), "written_count": 0, "skipped_count": 0}

    res["sidecars"] = sidecar_res
    return res


@app.get("/api/rollbacks")
def get_rollbacks() -> dict[str, Any]:
    return {"batches": bridge_client.list_rollback_batches()}


@app.post("/api/rollback")
async def run_rollback(req: RollbackRequest) -> dict[str, Any]:
    import json

    try:
        res = await bridge_client.rollback_batch(req.batch_id, dry_run=req.dry_run)
    except bridge_client.BridgeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # Also remove any GeoSync-created .xmp sidecars recorded in this batch
    safe_name = Path(req.batch_id).name
    if not safe_name.endswith(".json"):
        safe_name += ".json"
    batch_file = config.ROLLBACK_DIR / safe_name
    if batch_file.exists():
        try:
            audit = json.loads(batch_file.read_text())
            sidecars = audit.get("xmp_sidecars") or []
            if sidecars:
                res["sidecars_removed"] = await track_client.remove_nas_sidecars(sidecars, dry_run=req.dry_run)
        except Exception as exc:
            res["sidecars_removed"] = {"status": "error", "error": str(exc)}
    return res


@app.get("/api/export.gpx", response_class=PlainTextResponse)
async def proxy_gpx(days: float = Query(default=5.0, ge=0.25, le=3650.0)) -> PlainTextResponse:
    import httpx

    end_dt = datetime.now(timezone.utc)
    start_dt = end_dt - timedelta(days=days)
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.get(
            f"{config.TRACKER_URL}/api/export.gpx",
            params={
                "start": start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end": end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        )
        r.raise_for_status()
        return PlainTextResponse(
            content=r.text,
            media_type="application/gpx+xml",
            headers={"Content-Disposition": 'attachment; filename="geosync-track.gpx"'},
        )
