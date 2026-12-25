from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

TRACKER_URL = os.getenv("TRACKER_URL", "http://127.0.0.1:8842").rstrip("/")
HA_URL = os.getenv("HA_URL", "http://homeassistant.local:8123").rstrip("/")
HA_TOKEN = os.getenv("HA_TOKEN", "")
PRIMARY_TRACKER_ENTITY = os.getenv("PRIMARY_TRACKER_ENTITY", "device_tracker.my_iphone")
VEHICLE_TRACKER_ENTITY = os.getenv("VEHICLE_TRACKER_ENTITY", "")

BRIDGE_APP_PATH = Path(
    os.getenv("BRIDGE_APP_PATH", str(ROOT_DIR / "bridge" / "GeoBridge.app"))
)
BRIDGE_BIN_PATH = BRIDGE_APP_PATH / "Contents" / "MacOS" / "GeoBridge"

DATA_DIR = Path(os.getenv("GEOSYNC_DATA_DIR", str(ROOT_DIR / "data")))
ROLLBACK_DIR = DATA_DIR / "rollbacks"
THUMB_CACHE_DIR = DATA_DIR / "thumbs"
SCAN_CACHE_DIR = DATA_DIR / "scans"

WEB_HOST = os.getenv("WEB_HOST", "127.0.0.1")
WEB_PORT = int(os.getenv("WEB_PORT", "8790"))
CARTO_API_KEY = os.getenv("CARTO_API_KEY", "").strip()
