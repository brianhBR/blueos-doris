"""Tests for the dive folder layout shared by the flash drive and the vehicle."""

import json
from pathlib import Path

import pytest

from doris.services import usb_layout, usb_storage
from doris.services.storage import _usb_layout_role


def _dive_finalize():
    # Imports the recorder, which needs GStreamer.
    return pytest.importorskip("doris.services.dive_finalize")


def _dive(tmp_path: Path, **record) -> Path:
    path = tmp_path / "dive_0031.json"
    path.write_text(json.dumps(record))
    return path


def test_bundle_name_is_the_utc_start_date_and_the_dive_name(tmp_path):
    dive = _dive(tmp_path)
    record = {"started_at": "2026-12-09T23:30:00-05:00", "dive_name": "Doris Hawaii Dock 3"}

    assert usb_layout.bundle_dir_name(record, dive) == "2026-12-10_Doris_Hawaii_Dock_3"


def test_bundle_name_drops_characters_a_fat_stick_cannot_hold(tmp_path):
    dive = _dive(tmp_path)
    record = {"started_at": "2026-12-09T10:00:00Z", "dive_name": ' Reef: "A"/B? . '}

    assert usb_layout.bundle_dir_name(record, dive) == "2026-12-09_Reef_AB"


def test_bundle_name_falls_back_to_the_dive_id(tmp_path):
    dive = _dive(tmp_path)
    record = {"started_at": "2026-12-09T10:00:00Z", "dive_name": "???"}

    assert usb_layout.bundle_dir_name(record, dive) == "2026-12-09_dive_0031"


def test_vehicle_logs_are_filed_by_kind():
    assert usb_layout.vehicle_log_subdir("dmesg.log") == "kernel"
    assert usb_layout.vehicle_log_subdir("doris.log.1") == "extension"
    assert usb_layout.vehicle_log_subdir("power.log") == "extension"


def test_science_files_lose_the_camera_prefix():
    assert usb_layout.science_name("radcam_20261209_on_bottom.mp4") == "20261209_on_bottom.mp4"
    assert usb_layout.science_name("20261209t1715_on_bottom.mp4") == "20261209t1715_on_bottom.mp4"


def test_snapshot_names_parse_with_and_without_the_camera_prefix():
    dive_finalize = _dive_finalize()
    for name in (
        "radcam_20261209_070358_on_bottom_00001.jpg",
        "20261209_070358_on_bottom_00001.jpg",
    ):
        match = dive_finalize._JPG_RE.match(name)
        assert match is not None
        assert match.group("phase") == "on_bottom"


def test_diagnostic_logs_split_into_kernel_and_extension(tmp_path, monkeypatch):
    dive_finalize = _dive_finalize()
    src = tmp_path / "persistent"
    src.mkdir()
    for name in ("doris.log", "power.log.1", "dmesg.log", "other.txt"):
        (src / name).write_text(name)
    monkeypatch.setattr(dive_finalize.persistent_log, "LOG_DIR", src)
    dest = tmp_path / "System Logs"

    dive_finalize._copy_diagnostic_logs(dest, dest, by_kind=True)

    assert (dest / "kernel" / "dmesg.log").is_file()
    assert (dest / "extension" / "doris.log").is_file()
    assert (dest / "extension" / "power.log.1").is_file()
    assert not list(dest.rglob("other.txt"))


def test_recording_bases_prefer_the_stick_then_older_locations(tmp_path, monkeypatch):
    data, usb = tmp_path / "data", tmp_path / "usb" / "DORIS"
    monkeypatch.setattr(usb_layout, "data_root", lambda: data)
    monkeypatch.setattr(usb_layout, "usb_root", lambda: usb)
    legacy = usb_layout.settings.ipcam_recordings_subdir.strip("/").strip()

    assert usb_layout.recording_bases() == [
        usb / "Unprocessed",
        data / "userdata" / "DORIS" / "Unprocessed",
        usb / legacy,
        data / legacy,
    ]

    monkeypatch.setattr(usb_layout, "usb_root", lambda: None)
    assert usb_layout.recording_root() == (
        data / "userdata" / "DORIS" / "Unprocessed",
        "internal",
    )


def test_an_unmounted_mount_point_is_not_offered(tmp_path, monkeypatch):
    """With no stick, /mnt/usb is a plain folder on the SD card."""
    monkeypatch.setattr(usb_storage, "_mount_point", lambda: str(tmp_path / "usb"))
    monkeypatch.setattr(usb_storage.os.path, "ismount", lambda _p: False)

    assert usb_storage._candidate_recording_bases("") == []

    monkeypatch.setattr(usb_storage.os.path, "ismount", lambda p: p == str(tmp_path / "usb"))
    assert usb_storage._candidate_recording_bases("")[0].startswith(str(tmp_path / "usb"))


def test_media_library_reads_the_dated_dive_folder():
    def role(path: str):
        return _usb_layout_role(Path(path))

    assert role("DORIS/2026-12-09_Reef/on_bottom.mp4") == ("2026-12-09_Reef", False)
    assert role("DORIS/2026-12-09_Reef/System Logs/autopilot/1.BIN") == (
        "2026-12-09_Reef",
        False,
    )
    assert role("DORIS/2026-12-09_Reef/System Logs/kernel/dmesg.log") == (None, True)
    assert role("DORIS/2026-12-09_Reef/System Logs/extension/doris.log") == (None, True)
    assert role("DORIS/Unprocessed/dive_20261209_070358/a.ts") == (
        "dive_20261209_070358",
        False,
    )
    # Sticks written by older builds.
    assert role("DORIS/dives/reef/video/a.mp4") == ("reef", False)
    assert role("DORIS/system/logs/doris.log") == (None, True)
    assert role("DORIS/userdata/ipcam_recordings/dive_x/a.ts") == (None, False)
    assert role("other/a.mp4") == (None, False)
