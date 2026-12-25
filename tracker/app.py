"""
GeoSync Permanent GPS Tracker
Archives Home Assistant device_tracker GPS coordinates permanently into SQLite (WAL mode)
via real-time HA WebSocket events + periodic REST history backfill.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import subprocess
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote
from xml.sax.saxutils import escape

import httpx
import websockets
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("geosync-tracker")

HA_URL = os.getenv("HA_URL", "http://homeassistant.local:8123").rstrip("/")
HA_TOKEN = os.getenv("HA_TOKEN", "")
TRACKED_ENTITIES = [
    e.strip()
    for e in os.getenv(
        "TRACKED_ENTITIES",
        "device_tracker.my_iphone",
    ).split(",")
    if e.strip()
]
PRIMARY_ENTITY = os.getenv(
    "PRIMARY_ENTITY",
    TRACKED_ENTITIES[0] if TRACKED_ENTITIES else "device_tracker.my_iphone",
)
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
PHOTOS_DIR = Path(os.getenv("PHOTOS_DIR", "/photos"))
DB_PATH = DATA_DIR / "tracks.sqlite"
INITIAL_BACKFILL_DAYS = int(os.getenv("INITIAL_BACKFILL_DAYS", "14"))
RECONCILE_INTERVAL_SECONDS = int(os.getenv("RECONCILE_INTERVAL_SECONDS", "21600"))

ws_connected = False
last_ws_event_utc: str | None = None
last_backfill_utc: str | None = None


def init_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gps_points (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entity_id TEXT NOT NULL,
                timestamp_utc TEXT NOT NULL,
                timestamp_epoch REAL NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                accuracy_m REAL,
                altitude_m REAL,
                vertical_accuracy_m REAL,
                state TEXT,
                source TEXT NOT NULL DEFAULT 'ha_ws',
                created_at_utc TEXT NOT NULL,
                UNIQUE(entity_id, timestamp_utc)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_gps_entity_epoch ON gps_points(entity_id, timestamp_epoch)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_gps_epoch ON gps_points(timestamp_epoch)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS exif_cache (
                rel_path TEXT PRIMARY KEY,
                file_size INTEGER NOT NULL,
                mtime REAL NOT NULL,
                exif_json TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL
            )
            """
        )
        conn.commit()


def parse_iso_utc(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def extract_point(state_obj: dict[str, Any], source: str) -> tuple[Any, ...] | None:
    eid = state_obj.get("entity_id")
    if not eid:
        return None
    attrs = state_obj.get("attributes") or {}
    lat = attrs.get("latitude")
    lon = attrs.get("longitude")
    if lat is None or lon is None:
        return None
    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except (TypeError, ValueError):
        return None
    if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
        return None
    if lat_f == 0.0 and lon_f == 0.0:
        return None

    ts_raw = state_obj.get("last_updated") or state_obj.get("last_changed")
    if not ts_raw:
        return None
    dt = parse_iso_utc(ts_raw)
    ts_iso = dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    def opt_float(val: Any) -> float | None:
        if val is None:
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    return (
        eid,
        ts_iso,
        dt.timestamp(),
        lat_f,
        lon_f,
        opt_float(attrs.get("gps_accuracy")),
        opt_float(attrs.get("altitude")),
        opt_float(attrs.get("vertical_accuracy")),
        str(state_obj.get("state") or ""),
        source,
        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


def insert_points(rows: list[tuple[Any, ...]]) -> int:
    if not rows:
        return 0
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.executemany(
            """
            INSERT OR IGNORE INTO gps_points (
                entity_id, timestamp_utc, timestamp_epoch, lat, lon,
                accuracy_m, altitude_m, vertical_accuracy_m, state, source, created_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
        return cur.rowcount


async def backfill_from_ha(days: int = 14) -> dict[str, Any]:
    global last_backfill_utc
    if not HA_TOKEN:
        logger.warning("HA_TOKEN is empty; skipping backfill")
        return {"inserted": 0, "scanned": 0, "error": "HA_TOKEN not configured"}

    headers = {"Authorization": f"Bearer {HA_TOKEN}"}
    entity_param = quote(",".join(TRACKED_ENTITIES))
    now = datetime.now(timezone.utc)
    total_scanned = 0
    total_inserted = 0

    async with httpx.AsyncClient(timeout=60.0) as client:
        # Query day-by-day so HA doesn't time out or truncate large history payloads
        for offset in range(days, 0, -1):
            t0 = (now - timedelta(days=offset)).strftime("%Y-%m-%dT%H:%M:%SZ")
            t1 = (now - timedelta(days=offset - 1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            url = f"{HA_URL}/api/history/period/{t0}?end_time={t1}&filter_entity_id={entity_param}"
            try:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                payload = resp.json()
            except Exception as exc:
                logger.error("Backfill failed for %s..%s: %s", t0, t1, exc)
                continue

            rows: list[tuple[Any, ...]] = []
            for series in payload:
                for item in series:
                    pt = extract_point(item, source="ha_history")
                    if pt:
                        rows.append(pt)
            total_scanned += len(rows)
            total_inserted += insert_points(rows)

        # Also snapshot current states
        for eid in TRACKED_ENTITIES:
            try:
                r = await client.get(f"{HA_URL}/api/states/{eid}", headers=headers)
                if r.status_code == 200:
                    pt = extract_point(r.json(), source="ha_state")
                    if pt:
                        total_scanned += 1
                        total_inserted += insert_points([pt])
            except Exception as exc:
                logger.warning("Current state snapshot failed for %s: %s", eid, exc)

    last_backfill_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    logger.info(
        "Backfill (%dd) complete: scanned=%d, newly_inserted=%d",
        days,
        total_scanned,
        total_inserted,
    )
    return {
        "days": days,
        "scanned": total_scanned,
        "inserted": total_inserted,
        "completed_at_utc": last_backfill_utc,
    }


async def ha_websocket_loop() -> None:
    global ws_connected, last_ws_event_utc
    if not HA_TOKEN:
        logger.warning("HA_TOKEN is empty; WebSocket listener disabled")
        return

    ws_url = HA_URL.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"
    tracked_set = set(TRACKED_ENTITIES)
    backoff = 2

    while True:
        try:
            async with websockets.connect(
                ws_url, ping_interval=30, ping_timeout=15, max_size=8 * 1024 * 1024
            ) as ws:
                hello = json.loads(await ws.recv())
                if hello.get("type") != "auth_required":
                    raise RuntimeError(f"Unexpected HA WS greeting: {hello}")

                await ws.send(json.dumps({"type": "auth", "access_token": HA_TOKEN}))
                auth_resp = json.loads(await ws.recv())
                if auth_resp.get("type") != "auth_ok":
                    raise RuntimeError(f"HA WS auth failed: {auth_resp}")

                await ws.send(
                    json.dumps(
                        {"id": 1, "type": "subscribe_events", "event_type": "state_changed"}
                    )
                )
                sub_resp = json.loads(await ws.recv())
                if not sub_resp.get("success"):
                    raise RuntimeError(f"HA WS subscribe failed: {sub_resp}")

                ws_connected = True
                backoff = 2
                logger.info("Connected to Home Assistant WebSocket; tracking %s", sorted(tracked_set))

                async for raw in ws:
                    msg = json.loads(raw)
                    if msg.get("type") != "event":
                        continue
                    data = (msg.get("event") or {}).get("data") or {}
                    eid = data.get("entity_id")
                    if eid not in tracked_set:
                        continue
                    new_state = data.get("new_state")
                    if not new_state:
                        continue
                    pt = extract_point(new_state, source="ha_ws")
                    if pt:
                        inserted = insert_points([pt])
                        last_ws_event_utc = pt[1]
                        if inserted:
                            logger.info(
                                "Archived live point %s @ %s (%.5f, %.5f, acc=%s)",
                                eid,
                                pt[1],
                                pt[3],
                                pt[4],
                                pt[5],
                            )
        except asyncio.CancelledError:
            ws_connected = False
            raise
        except Exception as exc:
            ws_connected = False
            logger.warning("HA WebSocket disconnected (%s); reconnecting in %ds", exc, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)


async def periodic_reconcile_loop() -> None:
    while True:
        await asyncio.sleep(RECONCILE_INTERVAL_SECONDS)
        try:
            await backfill_from_ha(days=2)
        except Exception as exc:
            logger.error("Periodic reconciliation failed: %s", exc)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    await backfill_from_ha(days=INITIAL_BACKFILL_DAYS)
    ws_task = asyncio.create_task(ha_websocket_loop())
    reconcile_task = asyncio.create_task(periodic_reconcile_loop())
    try:
        yield
    finally:
        ws_task.cancel()
        reconcile_task.cancel()
        await asyncio.gather(ws_task, reconcile_task, return_exceptions=True)


app = FastAPI(title="GeoSync Permanent GPS Tracker", version="1.0.0", lifespan=lifespan)


@app.get("/api/health")
def health() -> dict[str, Any]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        total = conn.execute("SELECT COUNT(*) AS c FROM gps_points").fetchone()["c"]
        per_entity = [
            dict(r)
            for r in conn.execute(
                """
                SELECT entity_id,
                       COUNT(*) AS count,
                       MIN(timestamp_utc) AS first_utc,
                       MAX(timestamp_utc) AS last_utc
                FROM gps_points
                GROUP BY entity_id
                ORDER BY entity_id
                """
            ).fetchall()
        ]
    db_size_bytes = DB_PATH.stat().st_size if DB_PATH.exists() else 0
    return {
        "status": "ok",
        "ws_connected": ws_connected,
        "last_ws_event_utc": last_ws_event_utc,
        "last_backfill_utc": last_backfill_utc,
        "primary_entity": PRIMARY_ENTITY,
        "tracked_entities": TRACKED_ENTITIES,
        "total_points": total,
        "db_size_bytes": db_size_bytes,
        "photos_dir_available": PHOTOS_DIR.exists() and PHOTOS_DIR.is_dir(),
        "entities": per_entity,
    }


def _query_points(
    entity_id: str | None = None,
    start: str | None = None,
    end: str | None = None,
    max_accuracy: float | None = None,
    limit: int = 50000,
) -> dict[str, Any]:
    target_entity = entity_id or PRIMARY_ENTITY
    clauses = ["entity_id = ?"]
    params: list[Any] = [target_entity]

    if start:
        try:
            clauses.append("timestamp_epoch >= ?")
            params.append(parse_iso_utc(start).timestamp())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid start timestamp: {exc}")
    if end:
        try:
            clauses.append("timestamp_epoch <= ?")
            params.append(parse_iso_utc(end).timestamp())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid end timestamp: {exc}")
    if max_accuracy is not None:
        clauses.append("(accuracy_m IS NULL OR accuracy_m <= ?)")
        params.append(max_accuracy)

    sql = f"""
        SELECT entity_id, timestamp_utc, timestamp_epoch, lat, lon,
               accuracy_m, altitude_m, state, source
        FROM gps_points
        WHERE {' AND '.join(clauses)}
        ORDER BY timestamp_epoch ASC
        LIMIT ?
    """
    params.append(limit)

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]

    return {"entity_id": target_entity, "count": len(rows), "points": rows}


@app.get("/api/points")
def get_points(
    entity_id: str | None = Query(default=None),
    start: str | None = Query(default=None, description="ISO8601 start timestamp (inclusive)"),
    end: str | None = Query(default=None, description="ISO8601 end timestamp (inclusive)"),
    max_accuracy: float | None = Query(default=None, description="Filter out points with accuracy_m > max_accuracy"),
    limit: int = Query(default=50000, ge=1, le=200000),
) -> dict[str, Any]:
    return _query_points(entity_id=entity_id, start=start, end=end, max_accuracy=max_accuracy, limit=limit)


@app.get("/api/export.gpx", response_class=PlainTextResponse)
def export_gpx(
    entity_id: str | None = Query(default=None),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
    max_accuracy: float | None = Query(default=100.0),
) -> PlainTextResponse:
    res = _query_points(entity_id=entity_id, start=start, end=end, max_accuracy=max_accuracy)
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="GeoSync Tracker" xmlns="http://www.topografix.com/GPX/1/1">',
        f"  <trk><name>{escape(res['entity_id'])}</name><trkseg>",
    ]
    for p in res["points"]:
        lines.append(f'    <trkpt lat="{p["lat"]:.7f}" lon="{p["lon"]:.7f}">')
        if p["altitude_m"] is not None:
            lines.append(f'      <ele>{p["altitude_m"]:.2f}</ele>')
        lines.append(f'      <time>{escape(p["timestamp_utc"])}</time>')
        lines.append("    </trkpt>")
    lines.extend(["  </trkseg></trk>", "</gpx>"])
    return PlainTextResponse(
        content="\n".join(lines),
        media_type="application/gpx+xml",
        headers={"Content-Disposition": f'attachment; filename="{res["entity_id"]}.gpx"'},
    )


@app.post("/api/backfill")
async def trigger_backfill(days: int = Query(default=12, ge=1, le=30)) -> dict[str, Any]:
    return await backfill_from_ha(days=days)


# ---------------------------------------------------------------------------
# icloudpd NAS Photo EXIF Lookup (Read-Only) & Safe .xmp Sidecar Sync
# ---------------------------------------------------------------------------


def _resolve_nas_photo(filename: str, creation_date: str | None) -> Path | None:
    """Locate a photo inside /photos/YYYY/MM/DD/ (checking ±1 day for UTC/local boundaries)."""
    if not filename or not PHOTOS_DIR.exists():
        return None
    safe_name = Path(filename).name
    if not safe_name or safe_name in (".", ".."):
        return None
    target_lower = safe_name.lower()

    candidate_days: list[datetime] = []
    if creation_date:
        try:
            dt_utc = parse_iso_utc(creation_date)
            # Check local date, UTC date, and ±1 day
            for delta_h in (-8, 0, -24, 24):
                d = dt_utc + timedelta(hours=delta_h)
                if not any(
                    (c.year, c.month, c.day) == (d.year, d.month, d.day)
                    for c in candidate_days
                ):
                    candidate_days.append(d)
        except ValueError:
            pass

    for d in candidate_days:
        day_dir = PHOTOS_DIR / f"{d.year:04d}" / f"{d.month:02d}" / f"{d.day:02d}"
        if not day_dir.is_dir():
            continue
        exact = day_dir / safe_name
        if exact.is_file():
            return exact
        # Case-insensitive fallback (.jpg vs .JPG)
        try:
            for entry in day_dir.iterdir():
                if entry.name.lower() == target_lower and entry.is_file():
                    return entry
        except OSError:
            continue
    return None


class ExifLookupItem(BaseModel):
    id: str
    filename: str
    creation_date: str | None = None


class ExifLookupRequest(BaseModel):
    items: list[ExifLookupItem]


@app.post("/api/exif/lookup")
def lookup_exif(req: ExifLookupRequest) -> dict[str, Any]:
    if not PHOTOS_DIR.exists():
        return {"status": "unavailable", "found": 0, "results": {}}

    resolved: dict[str, Path] = {}
    for item in req.items:
        p = _resolve_nas_photo(item.filename, item.creation_date)
        if p is not None:
            resolved[item.id] = p

    if not resolved:
        return {"status": "ok", "found": 0, "results": {}}

    results: dict[str, dict[str, Any]] = {}
    to_scan: list[tuple[str, str, Path, int, float]] = []

    with sqlite3.connect(DB_PATH) as conn:
        for asset_id, path in resolved.items():
            try:
                st = path.stat()
            except OSError:
                continue
            rel_path = str(path.relative_to(PHOTOS_DIR))
            row = conn.execute(
                "SELECT file_size, mtime, exif_json FROM exif_cache WHERE rel_path = ?",
                (rel_path,),
            ).fetchone()
            if row and row[0] == st.st_size and abs(row[1] - st.st_mtime) < 1e-3:
                cached = json.loads(row[2])
                cached["nas_rel_path"] = rel_path
                results[asset_id] = cached
            else:
                to_scan.append((asset_id, rel_path, path, st.st_size, st.st_mtime))

    if to_scan:
        # Batched exiftool invocation (fast, read-only)
        cmd = [
            "exiftool",
            "-j",
            "-n",
            "-Make",
            "-Model",
            "-LensModel",
            "-Software",
            "-DateTimeOriginal",
            "-OffsetTimeOriginal",
            "-GPSLatitude",
            "-GPSLongitude",
            *[str(x[2]) for x in to_scan],
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            parsed = json.loads(proc.stdout) if proc.stdout.strip() else []
        except Exception as exc:
            logger.error("exiftool lookup failed: %s", exc)
            parsed = []

        by_source: dict[str, dict[str, Any]] = {
            str(entry.get("SourceFile", "")): entry for entry in parsed
        }
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        cache_rows: list[tuple[Any, ...]] = []

        for asset_id, rel_path, path, fsize, fmtime in to_scan:
            raw = by_source.get(str(path), {})
            exif_obj = {
                "make": str(raw["Make"]).strip() if raw.get("Make") else None,
                "model": str(raw["Model"]).strip() if raw.get("Model") else None,
                "software": str(raw["Software"]).strip() if raw.get("Software") else None,
                "lens_model": str(raw["LensModel"]).strip() if raw.get("LensModel") else None,
                "date_time_original": str(raw["DateTimeOriginal"]) if raw.get("DateTimeOriginal") else None,
                "offset_time_original": str(raw["OffsetTimeOriginal"]) if raw.get("OffsetTimeOriginal") else None,
                "exif_has_gps": (raw.get("GPSLatitude") is not None and raw.get("GPSLongitude") is not None),
                "nas_rel_path": rel_path,
            }
            results[asset_id] = exif_obj
            cache_rows.append((rel_path, fsize, fmtime, json.dumps(exif_obj), now_iso))

        if cache_rows:
            with sqlite3.connect(DB_PATH) as conn:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO exif_cache (rel_path, file_size, mtime, exif_json, updated_at_utc)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    cache_rows,
                )
                conn.commit()

    return {"status": "ok", "found": len(results), "results": results}


def _to_xmp_gps(value: float, pos_ref: str, neg_ref: str) -> tuple[str, str]:
    ref = pos_ref if value >= 0 else neg_ref
    abs_val = abs(value)
    deg = int(abs_val)
    minutes = (abs_val - deg) * 60.0
    return f"{deg},{minutes:.6f}{ref}", ref


def _render_xmp_sidecar(lat: float, lon: float, altitude: float | None = None) -> str:
    lat_str, lat_ref = _to_xmp_gps(lat, "N", "S")
    lon_str, lon_ref = _to_xmp_gps(lon, "E", "W")
    alt_lines = ""
    if altitude is not None:
        alt_ref = "0" if altitude >= 0 else "1"
        alt_num = int(round(abs(altitude) * 100))
        alt_lines = (
            f"\n      exif:GPSAltitude=\"{alt_num}/100\""
            f"\n      exif:GPSAltitudeRef=\"{alt_ref}\""
        )
    return (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="GeoSync">\n'
        '  <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
        '    <rdf:Description rdf:about=""\n'
        '      xmlns:exif="http://ns.adobe.com/exif/1.0/"\n'
        '      xmlns:xmp="http://ns.adobe.com/xap/1.0/"\n'
        '      xmp:CreatorTool="GeoSync"\n'
        f'      exif:GPSLatitude="{lat_str}"\n'
        f'      exif:GPSLatitudeRef="{lat_ref}"\n'
        f'      exif:GPSLongitude="{lon_str}"\n'
        f'      exif:GPSLongitudeRef="{lon_ref}"{alt_lines}/>\n'
        '  </rdf:RDF>\n'
        '</x:xmpmeta>\n'
        '<?xpacket end="w"?>\n'
    )


class SidecarWriteItem(BaseModel):
    id: str
    filename: str
    creation_date: str | None = None
    lat: float = Field(..., ge=-90.0, le=90.0)
    lon: float = Field(..., ge=-180.0, le=180.0)
    altitude: float | None = None


class SidecarWriteRequest(BaseModel):
    items: list[SidecarWriteItem]
    dry_run: bool = False


@app.post("/api/sidecars/write")
def write_sidecars(req: SidecarWriteRequest) -> dict[str, Any]:
    """
    Non-destructively write .xmp sidecars next to matching icloudpd files in /photos.
    HARD INVARIANT: Never modifies original media files and never overwrites an existing .xmp.
    """
    if not PHOTOS_DIR.exists():
        raise HTTPException(status_code=503, detail="PHOTOS_DIR not mounted")

    photos_root = PHOTOS_DIR.resolve()
    written: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for item in req.items:
        if item.lat == 0.0 and item.lon == 0.0:
            skipped.append({"id": item.id, "filename": item.filename, "reason": "invalid_coordinates"})
            continue
        orig = _resolve_nas_photo(item.filename, item.creation_date)
        if orig is None:
            skipped.append({"id": item.id, "filename": item.filename, "reason": "not_found_on_nas"})
            continue

        # Immich looks for `<original_filename>.xmp` (e.g. DSC05756.JPG.xmp)
        sidecar = Path(str(orig) + ".xmp").resolve()
        if photos_root not in sidecar.parents or sidecar.suffix.lower() != ".xmp":
            skipped.append({"id": item.id, "filename": item.filename, "reason": "unsafe_path"})
            continue
        if sidecar.exists():
            skipped.append({"id": item.id, "filename": item.filename, "reason": "sidecar_already_exists"})
            continue

        rel_sidecar = str(sidecar.relative_to(photos_root))
        if not req.dry_run:
            xmp_content = _render_xmp_sidecar(item.lat, item.lon, item.altitude)
            sidecar.write_text(xmp_content, encoding="utf-8")
            try:
                os.chmod(sidecar, 0o666)
            except OSError:
                pass

        written.append(
            {
                "id": item.id,
                "filename": item.filename,
                "sidecar_rel_path": rel_sidecar,
                "lat": item.lat,
                "lon": item.lon,
            }
        )

    return {
        "status": "ok",
        "dry_run": req.dry_run,
        "written_count": len(written),
        "skipped_count": len(skipped),
        "written": written,
        "skipped": skipped,
    }


class SidecarRemoveRequest(BaseModel):
    sidecar_rel_paths: list[str]
    dry_run: bool = False


@app.post("/api/sidecars/remove")
def remove_sidecars(req: SidecarRemoveRequest) -> dict[str, Any]:
    """Rollback helper: ONLY deletes .xmp files inside /photos created by GeoSync."""
    if not PHOTOS_DIR.exists():
        raise HTTPException(status_code=503, detail="PHOTOS_DIR not mounted")

    photos_root = PHOTOS_DIR.resolve()
    removed: list[str] = []
    skipped: list[dict[str, str]] = []

    for rel in req.sidecar_rel_paths:
        target = (photos_root / rel).resolve()
        if photos_root not in target.parents or target.suffix.lower() != ".xmp":
            skipped.append({"path": rel, "reason": "unsafe_path"})
            continue
        if not target.exists():
            skipped.append({"path": rel, "reason": "not_found"})
            continue
        try:
            content = target.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            skipped.append({"path": rel, "reason": "unreadable"})
            continue
        if 'CreatorTool="GeoSync"' not in content:
            skipped.append({"path": rel, "reason": "not_created_by_geosync"})
            continue
        if not req.dry_run:
            target.unlink()
        removed.append(rel)

    return {
        "status": "ok",
        "dry_run": req.dry_run,
        "removed_count": len(removed),
        "skipped_count": len(skipped),
        "removed": removed,
        "skipped": skipped,
    }

