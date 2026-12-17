"""Where a dive's files live, on the flash drive or on the vehicle without one.

Both places hold the same tree::

    DORIS/
      2026-12-09_DorisHawaiiDock3/   videos, photos and the telemetry CSV
        System Logs/
          autopilot/                 ArduPilot BIN logs
          telemetry/                 BlueOS recorder .mcap
          dive_record/               dive record and video manifest
          camera/                    camera stream log, RadCam Spy logs
          kernel/                    dmesg
          extension/                 DORIS extension logs
      Unprocessed/dive_<stamp>/      recordings waiting to be processed

On a flash drive ``DORIS/`` is at the root of the stick.  Without one it is
``userdata/DORIS`` under the data root, on the SD card, where BlueOS keeps it
across container reinstalls.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path

from ..config import settings
from . import usb_storage

UNPROCESSED = "Unprocessed"
SYSTEM_LOGS = "System Logs"
AUTOPILOT = "autopilot"
TELEMETRY = "telemetry"
DIVE_RECORD = "dive_record"
CAMERA = "camera"
KERNEL = "kernel"
EXTENSION = "extension"

# Characters exFAT and Windows refuse in a file name.
_UNSAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_RECORDER_PREFIX = "radcam_"


def doris_folder() -> str:
    return settings.usb_doris_folder.strip("/").strip() or "DORIS"


def data_root() -> Path:
    return Path(os.environ.get("DORIS_DATA_ROOT", "/tmp/storage"))


def internal_root() -> Path:
    """``DORIS/`` on the SD card, used whenever no flash drive is mounted."""
    return data_root() / "userdata" / doris_folder()


def usb_root() -> Path | None:
    """``DORIS/`` on a mounted, roomy flash drive, or None."""
    base = usb_storage.get_recording_dir_if_available("")
    return Path(base) if base else None


def active_root() -> tuple[Path, bool]:
    """The root new output goes to, and whether it is the flash drive."""
    usb = usb_root()
    if usb is not None:
        return usb, True
    return internal_root(), False


def recording_root() -> tuple[Path, str]:
    """Where the recorder writes, labelled ``"usb"`` or ``"internal"``."""
    root, on_usb = active_root()
    return root / UNPROCESSED, "usb" if on_usb else "internal"


def recording_bases() -> list[Path]:
    """Every folder a dive's ``dive_<stamp>/`` recording may be in.

    The two ``userdata/ipcam_recordings`` entries are where builds before the
    ``Unprocessed`` folder recorded, so those dives can still be processed.
    """
    legacy = settings.ipcam_recordings_subdir.strip("/").strip()
    bases: list[Path] = []
    usb = usb_root()
    if usb is not None:
        bases.append(usb / UNPROCESSED)
    bases.append(internal_root() / UNPROCESSED)
    if usb is not None:
        bases.append(usb / legacy)
    bases.append(data_root() / legacy)
    return bases


def bundle_dir_name(record: dict, dive_file: Path) -> str:
    """``<UTC start date>_<dive name>``, e.g. ``2026-12-09_DorisHawaiiDock3``.

    The name is kept as typed apart from characters a FAT stick cannot hold.
    A dive without a name uses its record id instead.
    """
    started = _parse_iso(record.get("started_at"))
    if started is None:
        try:
            started = datetime.fromtimestamp(dive_file.stat().st_mtime, tz=timezone.utc)
        except OSError:
            started = datetime.now(tz=timezone.utc)
    name = _UNSAFE_NAME_RE.sub("", str(record.get("dive_name") or ""))
    # Trailing dots and spaces are silently dropped by Windows, and a leading
    # dot hides the folder on macOS and Linux.
    name = re.sub(r"\s+", "_", name.strip(" .")).strip("_")
    return f"{started:%Y-%m-%d}_{name or dive_file.stem}"


def vehicle_log_subdir(name: str) -> str:
    """``kernel`` for dmesg captures, ``extension`` for everything else."""
    return KERNEL if name.lower().startswith("dmesg") else EXTENSION


def science_name(name: str) -> str:
    """A recording's file name without the camera's ``radcam_`` prefix."""
    if name.lower().startswith(_RECORDER_PREFIX):
        return name[len(_RECORDER_PREFIX):]
    return name


def internal_free_mb() -> float | None:
    """Free space on the SD card that holds BlueOS and internal recordings."""
    path = internal_root()
    while not path.exists() and path != path.parent:
        path = path.parent
    try:
        st = os.statvfs(path)
    except (OSError, AttributeError):
        return None
    return round((st.f_bavail * st.f_frsize) / (1024 * 1024), 1)


def internal_storage_low() -> bool:
    free = internal_free_mb()
    return free is not None and free < float(settings.internal_min_free_mb)


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
