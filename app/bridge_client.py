from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from . import config


class BridgeError(RuntimeError):
    pass


async def _run_bridge(args: list[str], timeout: float = 180.0) -> dict[str, Any]:
    if not config.BRIDGE_APP_PATH.exists():
        raise BridgeError(
            f"GeoBridge.app not found at {config.BRIDGE_APP_PATH}. Run bridge/build.sh first."
        )

    # Launch via macOS LaunchServices (`open -W -n`) so macOS TCC attributes
    # Photos permission to GeoBridge.app rather than the parent shell/terminal.
    with tempfile.TemporaryDirectory(prefix="geosync_bridge_") as tmpdir:
        out_path = Path(tmpdir) / "stdout.json"
        err_path = Path(tmpdir) / "stderr.txt"
        cmd = [
            "open",
            "-W",
            "-n",
            "--stdout",
            str(out_path),
            "--stderr",
            str(err_path),
            str(config.BRIDGE_APP_PATH),
            "--args",
            *args,
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, open_stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise BridgeError(f"GeoBridge timed out after {timeout}s")

        # Handle the case where `open -W` returns slightly early for fast-exiting helper processes
        deadline = asyncio.get_event_loop().time() + min(timeout, 30.0)
        out_text = ""
        parsed: dict[str, Any] | None = None
        while True:
            if out_path.exists():
                out_text = out_path.read_text(encoding="utf-8", errors="replace").strip()
                if out_text:
                    try:
                        parsed = json.loads(out_text)
                        break
                    except json.JSONDecodeError:
                        pass
            if asyncio.get_event_loop().time() >= deadline:
                break
            await asyncio.sleep(0.15)

        if parsed is None:
            err_text = err_path.read_text(encoding="utf-8", errors="replace").strip() if err_path.exists() else ""
            open_err = open_stderr.decode("utf-8", errors="replace").strip()
            raise BridgeError(
                f"GeoBridge did not return valid JSON (exit={proc.returncode}). "
                f"stdout={out_text[:300]!r} stderr={err_text[:300]!r} open={open_err[:200]!r}"
            )

        if parsed.get("status") == "error":
            raise BridgeError(parsed.get("error", "GeoBridge reported an error"))
        return parsed


async def check_auth() -> dict[str, Any]:
    return await _run_bridge(["auth"], timeout=15.0)


def trigger_auth_prompt() -> dict[str, Any]:
    """Launch GeoBridge.app via macOS LaunchServices (`open`) so macOS presents the Photos TCC prompt cleanly."""
    if not config.BRIDGE_APP_PATH.exists():
        raise BridgeError(f"GeoBridge.app not found at {config.BRIDGE_APP_PATH}")
    subprocess.Popen(["open", "-n", str(config.BRIDGE_APP_PATH)])
    return {
        "status": "prompt_launched",
        "message": "Launched GeoBridge.app — click 'Allow Full Access' on the macOS Photos prompt, then refresh status.",
    }


async def scan_photos(
    days: float | None = 5.0,
    start_iso: str | None = None,
    end_iso: str | None = None,
    skip_exif: bool = False,
    include_all_bursts: bool = False,
) -> dict[str, Any]:
    args = ["scan"]
    if start_iso:
        args.extend(["--start", start_iso])
    elif days is not None:
        args.extend(["--days", str(days)])
    if end_iso:
        args.extend(["--end", end_iso])
    if skip_exif:
        args.append("--skip-exif")
    if include_all_bursts:
        args.append("--include-all-bursts")
    return await _run_bridge(args, timeout=300.0)


async def get_thumbnail_path(asset_id: str, size: int = 360) -> Path:
    config.THUMB_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(f"{asset_id}:{size}".encode()).hexdigest()[:24]
    out_path = config.THUMB_CACHE_DIR / f"{key}.jpg"
    if out_path.exists() and out_path.stat().st_size > 0:
        return out_path
    await _run_bridge(
        ["thumb", "--id", asset_id, "--out", str(out_path), "--size", str(size)],
        timeout=30.0,
    )
    return out_path


async def apply_plan(
    items: list[dict[str, Any]],
    batch_size: int = 25,
    dry_run: bool = False,
) -> dict[str, Any]:
    config.ROLLBACK_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
        json.dump({"items": items}, tf, indent=2)
        plan_path = Path(tf.name)
    try:
        args = [
            "apply",
            "--plan",
            str(plan_path),
            "--rollback-dir",
            str(config.ROLLBACK_DIR),
            "--batch-size",
            str(max(1, min(50, batch_size))),
        ]
        if dry_run:
            args.append("--dry-run")
        return await _run_bridge(args, timeout=300.0)
    finally:
        plan_path.unlink(missing_ok=True)


def list_rollback_batches() -> list[dict[str, Any]]:
    config.ROLLBACK_DIR.mkdir(parents=True, exist_ok=True)
    batches: list[dict[str, Any]] = []
    for p in sorted(config.ROLLBACK_DIR.glob("batch_*.json"), reverse=True):
        try:
            data = json.loads(p.read_text())
            batches.append(
                {
                    "batch_id": data.get("batch_id", p.stem),
                    "file": p.name,
                    "created_at_utc": data.get("created_at_utc"),
                    "applied_count": data.get("applied_count", 0),
                    "skipped_count": data.get("skipped_count", 0),
                    "error": data.get("error"),
                    "sample_files": [
                        a.get("filename") or a.get("id") for a in data.get("applied", [])[:5]
                    ],
                }
            )
        except Exception:
            continue
    return batches


async def rollback_batch(batch_id: str, dry_run: bool = False) -> dict[str, Any]:
    # Prevent path traversal
    safe_name = Path(batch_id).name
    if not safe_name.endswith(".json"):
        safe_name += ".json"
    batch_path = config.ROLLBACK_DIR / safe_name
    if not batch_path.exists():
        raise BridgeError(f"Rollback batch file not found: {safe_name}")
    args = ["rollback", "--batch", str(batch_path)]
    if dry_run:
        args.append("--dry-run")
    return await _run_bridge(args, timeout=300.0)
