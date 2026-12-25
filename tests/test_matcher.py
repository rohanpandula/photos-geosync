from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.matcher import MatchConfig, run_matching


def _ts(hour: int, minute: int = 0, day: int = 21) -> str:
    return datetime(2026, 12, day, hour, minute, 0, tzinfo=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )


def _ha_pt(hour: int, minute: int, lat: float, lon: float, acc: float = 5.0, day: int = 21) -> dict:
    iso = _ts(hour, minute, day)
    return {
        "entity_id": "device_tracker.my_iphone",
        "timestamp_utc": iso,
        "timestamp_epoch": datetime(2026, 12, day, hour, minute, 0, tzinfo=timezone.utc).timestamp(),
        "lat": lat,
        "lon": lon,
        "accuracy_m": acc,
        "altitude_m": 15.0,
        "source": "ha_history",
    }


def _camera_asset(
    asset_id: str,
    hour: int,
    minute: int,
    *,
    make: str = "NIKON CORPORATION",
    model: str = "NIKON Z f",
    filename: str = "DSC_0001.NEF",
    location: dict | None = None,
    is_screenshot: bool = False,
    software: str | None = None,
    media_type: str = "image",
    can_edit: bool = True,
    day: int = 21,
) -> dict:
    return {
        "id": asset_id,
        "creation_date": _ts(hour, minute, day),
        "media_type": media_type,
        "is_screenshot": is_screenshot,
        "is_live_photo": False,
        "can_edit_properties": can_edit,
        "pixel_width": 6048,
        "pixel_height": 4032,
        "duration": 0.0,
        "filename": filename,
        "uti": "com.nikon.raw-image",
        "location": location,
        "exif": {
            "make": make,
            "model": model,
            "software": software,
            "lens_model": "NIKKOR Z 40mm f/2",
            "date_time_original": "2026:12:21 18:00:00",
            "offset_time_original": "-08:00",
            "exif_has_gps": location is not None,
        },
        "exif_source": "local_original",
    }


def test_stationary_dwell_does_not_fail_over_two_hour_gap():
    # Two-hour stay at the same landmark (~25m GPS drift) -> stationary dwell, not ambiguous
    ha = [
        _ha_pt(17, 12, 37.76940, -122.48620, acc=5.0),
        _ha_pt(19, 12, 37.76925, -122.48605, acc=8.0),
    ]
    assets = [_camera_asset("cam-1", 18, 15)]
    res = run_matching(assets, ha, MatchConfig())

    assert len(res["proposals"]) == 1
    m = res["proposals"][0]["match"]
    assert m["status"] == "matched"
    assert m["source"] == "stationary_dwell"
    assert m["confidence"] == "high"
    assert m["auto_approve"] is True
    assert abs(m["lat"] - 37.7693) < 0.001
    assert abs(m["lon"] - (-122.4861)) < 0.001


def test_iphone_photo_takes_priority_over_ha_gps():
    ha = [
        _ha_pt(14, 0, 37.77000, -122.48000, acc=15.0),
        _ha_pt(14, 10, 37.77010, -122.48010, acc=15.0),
    ]
    iphone = _camera_asset(
        "ip-1",
        14,
        4,
        make="Apple",
        model="iPhone 16 Pro",
        filename="IMG_1234.HEIC",
        location={"lat": 37.77250, "lon": -122.48200, "altitude": 22.0, "horizontal_accuracy": 4.0},
    )
    cam = _camera_asset("cam-2", 14, 5)
    res = run_matching([iphone, cam], ha, MatchConfig())

    assert res["summary"]["iphone_anchors"] == 1
    assert len(res["proposals"]) == 1
    m = res["proposals"][0]["match"]
    assert m["source"] == "iphone_photo"
    assert m["confidence"] == "high"
    assert m["lat"] == pytest.approx(37.77250, abs=1e-5)
    assert m["lon"] == pytest.approx(-122.48200, abs=1e-5)


def test_short_moving_segment_interpolates_linearly():
    ha = [
        _ha_pt(16, 0, 37.81000, -122.47800, acc=5.0),
        _ha_pt(16, 4, 37.83000, -122.49800, acc=5.0),
    ]
    cam = _camera_asset("cam-3", 16, 2)
    res = run_matching([cam], ha, MatchConfig())

    m = res["proposals"][0]["match"]
    assert m["status"] == "matched"
    assert m["source"] == "track_interpolated"
    assert m["lat"] == pytest.approx(37.82000, abs=1e-4)
    assert m["lon"] == pytest.approx(-122.48800, abs=1e-4)
    assert m["confidence"] == "medium"


def test_ambiguous_long_gap_with_large_move_refuses_auto_approve():
    # Two stops >3 km apart with a >2h silence window -> refuse to auto-approve
    ha = [
        _ha_pt(17, 12, 37.76940, -122.48620, acc=5.0),
        _ha_pt(19, 25, 37.80240, -122.40580, acc=5.0),
    ]
    cam = _camera_asset("cam-4", 18, 20)
    res = run_matching([cam], ha, MatchConfig())

    m = res["proposals"][0]["match"]
    assert m["status"] == "ambiguous"
    assert m["confidence"] == "low"
    assert m["auto_approve"] is False
    assert m["before"] is not None and m["after"] is not None


def test_accuracy_spike_is_filtered_out():
    ha = [
        _ha_pt(15, 0, 37.80800, -122.41770, acc=8.0),
        _ha_pt(15, 5, 38.50000, -123.50000, acc=250.0),  # bad cell-tower spike
        _ha_pt(15, 10, 37.80810, -122.41765, acc=10.0),
    ]
    cam = _camera_asset("cam-5", 15, 5)
    res = run_matching([cam], ha, MatchConfig(max_accuracy_m=100.0))

    m = res["proposals"][0]["match"]
    assert m["source"] == "stationary_dwell"
    assert abs(m["lat"] - 37.80805) < 0.001


def test_exclusions_and_never_overwrite_existing_gps():
    ha = [_ha_pt(12, 0, 37.76940, -122.48620)]
    assets = [
        # Already has GPS -> MUST NOT be proposed
        _camera_asset("has-gps", 12, 1, location={"lat": 37.8, "lon": -122.4, "altitude": None, "horizontal_accuracy": 5.0}),
        # Screenshot -> excluded
        _camera_asset("shot", 12, 1, make="", model="", filename="IMG_9999.PNG", is_screenshot=True),
        # Film scan -> excluded
        _camera_asset("scan", 12, 1, make="Nikon", model="F6", software="NegPy 1.4", filename="F6_001.JPG"),
        # Downloaded image (no camera EXIF) -> excluded
        _camera_asset("meme", 12, 1, make="", model="", filename="saved_image.jpg"),
        # Read-only shared album photo -> excluded
        _camera_asset("readonly", 12, 1, can_edit=False),
        # Real untagged Sony photo -> ELIGIBLE
        _camera_asset("sony-ok", 12, 1, make="SONY", model="ILCE-7CR", filename="DSC03046.ARW"),
    ]
    res = run_matching(assets, ha, MatchConfig())

    assert [p["id"] for p in res["proposals"]] == ["sony-ok"]
    assert res["summary"]["already_tagged"] == 1
    assert res["summary"]["excluded"] == 4


def test_implausible_speed_jump_flagged_ambiguous():
    ha = [
        _ha_pt(10, 0, 37.7700, -122.4200, acc=5.0),
        _ha_pt(10, 5, 38.2700, -122.4200, acc=5.0),  # ~55 km in 5 min = ~415 mph
    ]
    cam = _camera_asset("cam-jump", 10, 2)
    res = run_matching([cam], ha, MatchConfig())

    m = res["proposals"][0]["match"]
    assert m["status"] == "ambiguous"
    assert m["source"] == "gps_jump_warning"
    assert m["auto_approve"] is False


def test_shared_library_foreign_iphone_photo_outlier_is_rejected():
    # User is in Monterey, while a Shared Library iPhone photo appears in San Francisco (~140 km away)
    ha = [
        _ha_pt(10, 0, 36.6002, -121.8947, acc=5.0, day=22),
        _ha_pt(12, 29, 36.6040, -121.8920, acc=5.0, day=22),
    ]
    trip_before = _camera_asset(
        "ip-trip1", 11, 28, day=22, make="Apple", model="iPhone 16 Pro", filename="IMG_0305.HEIC",
        location={"lat": 36.6005, "lon": -121.8945, "altitude": 20.0, "horizontal_accuracy": 5.0},
    )
    foreign_home = _camera_asset(
        "ip-other", 11, 44, day=22, make="Apple", model="iPhone 14", filename="IMG_6133.HEIC",
        location={"lat": 37.7749, "lon": -122.4194, "altitude": 180.0, "horizontal_accuracy": 5.0},
    )
    trip_after = _camera_asset(
        "ip-trip2", 12, 26, day=22, make="Apple", model="iPhone 16 Pro", filename="IMG_0306.HEIC",
        location={"lat": 36.6010, "lon": -121.8942, "altitude": 20.0, "horizontal_accuracy": 5.0},
    )
    cam = _camera_asset("cam-trip", 11, 37, day=22)

    res = run_matching([trip_before, foreign_home, trip_after, cam], ha, MatchConfig())
    assert res["summary"]["rejected_anchor_outliers"] == 1
    m = res["proposals"][0]["match"]
    assert m["status"] == "matched"
    assert m["confidence"] == "high"
    # Must stay in Monterey, NOT jump to San Francisco
    assert abs(m["lat"] - 36.6008) < 0.005
    assert abs(m["lon"] - (-121.8943)) < 0.005


def test_overnight_ha_stationary_dwell_succeeds_while_photo_only_long_gap_stays_conservative():
    # 18-hour HA dwell at the same spot -> High confidence because HA iOS app wakes on exit
    ha = [
        _ha_pt(12, 45, 37.77490, -122.41940, acc=5.0, day=24),
        _ha_pt(11, 39, 37.77493, -122.41943, acc=5.0, day=25),
    ]
    cam = _camera_asset("cam-evening", 21, 57, day=24)
    res_ha = run_matching([cam], ha, MatchConfig())
    m_ha = res_ha["proposals"][0]["match"]
    assert m_ha["source"] == "stationary_dwell"
    assert m_ha["confidence"] == "high"
    assert m_ha["auto_approve"] is True

    # Same 18-hour gap with ONLY iPhone photos (no HA) -> should NOT auto-approve
    ip1 = _camera_asset(
        "ip-1", 12, 45, day=24, make="Apple", model="iPhone", filename="IMG_1.HEIC",
        location={"lat": 37.77490, "lon": -122.41940, "altitude": None, "horizontal_accuracy": 5.0},
    )
    ip2 = _camera_asset(
        "ip-2", 11, 39, day=25, make="Apple", model="iPhone", filename="IMG_2.HEIC",
        location={"lat": 37.77493, "lon": -122.41943, "altitude": None, "horizontal_accuracy": 5.0},
    )
    res_no_ha = run_matching([ip1, ip2, cam], [], MatchConfig())
    assert res_no_ha["proposals"][0]["match"]["auto_approve"] is False
