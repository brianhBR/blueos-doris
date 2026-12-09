"""Helpers for reading persisted dive records (dives/dive_NNNN.json).

Kept free of web-framework imports so the logic is unit-testable without
standing up the Robyn app.
"""

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from .binlog import read_lastlog_num

logger = logging.getLogger(__name__)

_DIVE_FILE_RE = re.compile(r"^dive_(\d{4})\.json$")


def write_json_atomic(path: Path, payload: dict) -> None:
    """Write JSON so an interrupted write cannot truncate the original.

    Payload power can be cut moments after a dive ends, and a half-written dive
    record or mission state would be unreadable on the next boot.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_text(json.dumps(payload, indent=2, default=str))
    os.replace(tmp, path)


def _lastlog_num() -> int | None:
    """The autopilot's latest log number, so later arm cycles can be excluded."""
    try:
        return read_lastlog_num()
    except Exception as e:
        logger.warning("Could not read LASTLOG at dive close: %s", e)
        return None


def update_active_dive_record(dives_dir: Path, new_status: str) -> Path | None:
    """Close the most recent active dive record. Returns its path, or None.

    The record is also marked as awaiting post-dive processing, which is what
    puts a "Process Dive" button on it in the UI.
    """
    dives_dir.mkdir(parents=True, exist_ok=True)
    candidates: list[tuple[int, Path]] = []
    for f in dives_dir.iterdir():
        m = _DIVE_FILE_RE.match(f.name)
        if m:
            candidates.append((int(m.group(1)), f))
    candidates.sort(reverse=True)

    for _, dive_file in candidates:
        try:
            record = json.loads(dive_file.read_text())
            if record.get("status") == "active":
                record["status"] = new_status
                record["ended_at"] = datetime.now(tz=timezone.utc).isoformat()
                end_num = _lastlog_num()
                if end_num is not None:
                    record.setdefault("bin_log_end_num", end_num)
                record.setdefault("processing_state", "pending")
                write_json_atomic(dive_file, record)
                logger.info("Dive record updated: %s -> %s", dive_file.name, new_status)
                return dive_file
        except Exception as e:
            logger.warning("Error reading %s: %s", dive_file.name, e)
    return None


def find_unstamped_dive_for_recording(
    dives_dir: Path, recording_stamp: str
) -> Path | None:
    """Find a terminal dive whose time window contains a recording stamp.

    UI status polling can mark a dive completed before the safe-surface
    quiesce runs.  In that race there is no active record left to annotate,
    although the recorder stamp still identifies the correct completed dive.
    Only unstamped terminal records are eligible, making repeated quiesce calls
    idempotent and preventing an old dive from being relinked.
    """
    try:
        recorded_at = datetime.strptime(
            recording_stamp, "%Y%m%d_%H%M%S"
        ).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    if not dives_dir.is_dir():
        return None

    candidates: list[tuple[int, Path]] = []
    for dive_file in dives_dir.iterdir():
        match = _DIVE_FILE_RE.match(dive_file.name)
        if match:
            candidates.append((int(match.group(1)), dive_file))
    candidates.sort(reverse=True)

    for _, dive_file in candidates:
        try:
            record = json.loads(dive_file.read_text())
            if record.get("status") not in ("completed", "cancelled"):
                continue
            if record.get("dive_stamp"):
                continue
            started = datetime.fromisoformat(
                str(record.get("started_at", "")).replace("Z", "+00:00")
            )
            ended = datetime.fromisoformat(
                str(record.get("ended_at", "")).replace("Z", "+00:00")
            )
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            if ended.tzinfo is None:
                ended = ended.replace(tzinfo=timezone.utc)
            if started <= recorded_at <= ended:
                return dive_file
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as e:
            logger.warning("Error matching recording stamp to %s: %s", dive_file.name, e)
    return None


def set_mission_terminal_status(mission_state_path: Path, new_status: str) -> None:
    """Mark mission_state.json completed or cancelled, if not already terminal."""
    if new_status not in ("cancelled", "completed"):
        return
    if not mission_state_path.exists():
        return
    try:
        ms = json.loads(mission_state_path.read_text())
        if ms.get("status") in ("completed", "cancelled"):
            return
        ms["status"] = new_status
        key = "cancelled_at" if new_status == "cancelled" else "completed_at"
        ms[key] = datetime.now(tz=timezone.utc).isoformat()
        write_json_atomic(mission_state_path, ms)
    except Exception as e:
        logger.warning("Failed to set mission status %s: %s", new_status, e)


def _latest_active_dive_file(dives_dir: Path) -> Path | None:
    """Return the path of the highest-numbered dive record still 'active'."""
    if not dives_dir.is_dir():
        return None
    candidates: list[tuple[int, Path]] = []
    for f in dives_dir.iterdir():
        m = _DIVE_FILE_RE.match(f.name)
        if m:
            candidates.append((int(m.group(1)), f))
    candidates.sort(reverse=True)
    for _, dive_file in candidates:
        try:
            record = json.loads(dive_file.read_text())
        except Exception as e:
            logger.warning("Error reading %s: %s", dive_file.name, e)
            continue
        if record.get("status") == "active":
            return dive_file
    return None


def attach_stamp_to_active_dive(dives_dir: Path, stamp: str) -> Path | None:
    """Record the recorder's dive stamp on the active dive, if it has none.

    Quiesce also stamps the record, but only when the dive ends cleanly; a
    power cut or a missed shutdown handshake would leave the footage with no
    link to its dive.  Stamping when recording starts closes that gap.  An
    existing stamp is never replaced.  Returns the file written, or None.
    """
    target = _latest_active_dive_file(dives_dir)
    if target is None:
        return None
    try:
        record = json.loads(target.read_text())
    except Exception as e:
        logger.warning("attach_stamp: unreadable %s: %s", target.name, e)
        return None
    if record.get("dive_stamp"):
        return None
    record["dive_stamp"] = stamp
    write_json_atomic(target, record)
    logger.info("Dive stamp %s attached to %s", stamp, target.name)
    return target


def append_camera_sample_to_dive(
    dives_dir: Path, sample: dict, *, dive_file: Path | None = None
) -> Path | None:
    """Append a camera-settings snapshot to a dive record.

    Camera ISP/encoder settings are not carried in the video stream, so DORIS
    samples them from the br4kcam-manager at key moments (dive start, on-bottom
    after AWB, recovery) and stores each snapshot under
    ``camera_settings_samples`` so the footage can be interpreted after the
    fact.

    Appends to ``dive_file`` when given, otherwise to the most recent active
    dive record.  Returns the file written, or ``None`` when there is no target
    (e.g. an AWB fired outside any dive).  Best-effort: swallows read errors and
    returns ``None`` rather than raising into a dive-critical code path.
    """
    target = dive_file if dive_file is not None else _latest_active_dive_file(dives_dir)
    if target is None or not target.exists():
        return None
    try:
        record = json.loads(target.read_text())
    except Exception as e:
        logger.warning("append_camera_sample: unreadable %s: %s", target.name, e)
        return None
    samples = record.get("camera_settings_samples")
    if not isinstance(samples, list):
        samples = []
    samples.append(sample)
    record["camera_settings_samples"] = samples
    write_json_atomic(target, record)
    return target


def find_latest_active_dive_record(dives_dir: Path) -> dict | None:
    """Return the highest-numbered dive record still marked 'active'.

    The persisted dive record reliably survives a vehicle restart, whereas
    the derived mission state can be lost, so this is used to reconstruct
    the active dive's configuration name for the banner (issue #38).  The
    returned dict includes a ``_dive_file`` key with the source filename.
    Returns ``None`` when there is no active record.
    """
    if not dives_dir.is_dir():
        return None
    candidates: list[tuple[int, Path]] = []
    for f in dives_dir.iterdir():
        m = _DIVE_FILE_RE.match(f.name)
        if m:
            candidates.append((int(m.group(1)), f))
    candidates.sort(reverse=True)
    for _, dive_file in candidates:
        try:
            record = json.loads(dive_file.read_text())
        except Exception as e:
            logger.warning("Error reading %s: %s", dive_file.name, e)
            continue
        if record.get("status") == "active":
            record["_dive_file"] = dive_file.name
            return record
    return None
