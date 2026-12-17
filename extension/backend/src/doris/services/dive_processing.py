"""Deferred post-dive processing.

Reaching the surface only quiesces the vehicle: the recorder is stopped, the
dive record is closed, and the payload is left in a state where the AGT can cut
power immediately.  Everything expensive -- ffmpeg, USB copies, telemetry
parsing -- happens here instead, when an operator presses "Process Dive" on the
Previous Dives page with the vehicle on deck and mains power available.

The job is a sequence of steps with individually reported status so the UI can
show which one is running and which ones were skipped.

Output goes to the dive's dated folder (see :mod:`usb_layout`) on the USB stick
when one is mounted and on the vehicle otherwise, so processing without a stick
produces the same complete dive folder.  Processing again once a stick is in
moves that folder onto it.

Nothing irreversible happens before it has been verified.  The ``.ts`` source
segments survive until the MP4s built from them have been probed, and every copy
is size-checked before a source is removed, the job reports success, or the
stick is declared safe to remove.
"""

import asyncio
import json
import logging
import os
import re
import shutil
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from ..config import blueos_services, settings
from . import binlog, dive_csv_export, usb_layout
from .dive_records import (
    find_unstamped_dive_for_recording,
    set_mission_terminal_status,
    update_active_dive_record,
    write_json_atomic,
)

logger = logging.getLogger(__name__)

_VEHICLE_LOG_RE = re.compile(r"^(?:doris|power|dmesg)\.log", re.IGNORECASE)

# Files a desktop OS leaves behind when the stick is browsed (macOS AppleDouble
# ``._*`` sidecars, Finder and Explorer caches).  Never mission data.
_OS_JUNK_RE = re.compile(r"^(?:\._.*|\.DS_Store|Thumbs\.db|desktop\.ini)$", re.IGNORECASE)


def _is_vehicle_log(path: Path) -> bool:
    """True for doris/power/dmesg diagnostics, which are not a dive's mission data."""
    return _VEHICLE_LOG_RE.match(path.name) is not None


def _same_size(src: Path, dest: Path) -> bool:
    try:
        return dest.is_file() and dest.stat().st_size == src.stat().st_size
    except OSError:
        return False


def _bundle_has_file(bundle_dir: Path, src: Path) -> bool:
    """True when the dive folder already holds a same-sized copy of ``src``."""
    names = {src.name, usb_layout.science_name(src.name)}
    if any(_same_size(src, bundle_dir / name) for name in names):
        return True
    try:
        return any(
            _same_size(src, dest) for name in names for dest in bundle_dir.rglob(name)
        )
    except OSError:
        return False


def _is_within(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base.resolve())
    except (OSError, ValueError):
        return False
    return True


def _prune_empty_workspace(parent: Path) -> None:
    """Remove ``Unprocessed/`` (or the old ``userdata/ipcam_recordings/``) once empty.

    ``rmdir`` refuses a folder that still holds another dive, so this never
    removes anything but empty directories.  The old location's ``userdata``
    parent is only pruned inside a ``DORIS`` folder: on the vehicle that name
    is the BlueOS data mount.
    """
    folders = [parent]
    if parent.parent.name == "userdata" and parent.parent.parent.name == usb_layout.doris_folder():
        folders.append(parent.parent)
    for folder in folders:
        try:
            folder.rmdir()
        except OSError:
            return


def _release_copied_working_dir(ctx: dict) -> str | None:
    """Remove the recording workspace once its files live in the dive folder.

    Recording writes ``DORIS/Unprocessed/dive_<stamp>/`` and processing moves
    or copies the mission files into the dated dive folder.  The workspace is
    removed only when every mission file has a same-sized copy there and every
    vehicle log has a copy under ``System Logs``.  That holds for a workspace on
    the vehicle copied to a stick too: the copies were verified, and keeping
    the originals would slowly fill the SD card.
    """
    dive_dir = ctx.get("dive_dir")
    bundle_dir = ctx.get("bundle_dir")
    if not isinstance(dive_dir, Path) or not isinstance(bundle_dir, Path):
        return None
    if not dive_dir.is_dir():
        return None
    resolved = dive_dir.resolve()
    # Only ever a recording workspace, never the dive folder or anything else.
    if _is_within(resolved, bundle_dir):
        return None
    if not any(_is_within(resolved, base) for base in usb_layout.recording_bases()):
        return None

    system_logs = bundle_dir / usb_layout.SYSTEM_LOGS
    try:
        files = [p for p in dive_dir.rglob("*") if p.is_file()]
    except OSError:
        return None
    for src in files:
        if _OS_JUNK_RE.match(src.name):
            continue
        # The workspace copy is finalize's snapshot of logs that kept growing,
        # so it never matches the later copy in System Logs by size.
        if _is_vehicle_log(src):
            kind = usb_layout.vehicle_log_subdir(src.name)
            if not (system_logs / kind / src.name).is_file():
                return None
            continue
        if not _bundle_has_file(bundle_dir, src):
            return None
    try:
        shutil.rmtree(dive_dir)
    except OSError as e:
        logger.warning("Could not remove recording workspace %s: %s", dive_dir, e)
        return None
    _prune_empty_workspace(dive_dir.parent)
    return dive_dir.name


def _release_transferred_bundle(ctx: dict) -> str | None:
    """Remove the vehicle's copy of a dive folder that was moved to the stick."""
    src = ctx.get("transfer_source")
    if not isinstance(src, Path) or not src.is_dir():
        return None
    try:
        shutil.rmtree(src)
    except OSError as e:
        logger.warning("Could not remove %s from the vehicle: %s", src, e)
        return None
    return src.name


# Refuse to start if the stick cannot hold the dive plus this much headroom,
# so we fail in the preflight step instead of halfway through a copy.  On the
# vehicle the headroom is the system reserve instead.
_USB_HEADROOM_MB = 128.0

# A RadCam Spy session counts as belonging to this dive if it overlaps the dive
# window at all.  Clocks between the two extensions can differ slightly, so the
# window is padded before testing for overlap.
_RADCAM_WINDOW_PAD = timedelta(minutes=5)

# radcam_<YYYYMMDD>_<HHMMSS>.ndjson, the name the spy extension opens a session
# with.  Anchored to the whole filename so an unrelated run of digits elsewhere
# in a name cannot be mistaken for a session start.
_RADCAM_LOG_RE = re.compile(
    r"^radcam_(?P<date>\d{8})_(?P<time>\d{6})\.ndjson$", re.IGNORECASE
)

_STEP_LABELS: tuple[tuple[str, str], ...] = (
    ("preflight", "Check dive and storage space"),
    ("transfer", "Move dive saved on the vehicle to USB"),
    ("video", "Build videos from segments"),
    ("verify_video", "Verify videos and release segments"),
    ("logs", "Collect vehicle logs"),
    ("radcam", "Collect RadCam Spy logs"),
    ("binlogs", "Save autopilot logs"),
    ("mcap", "Save telemetry log"),
    ("csv", "Export telemetry CSV"),
    ("media", "Save videos and photos"),
    ("record", "Save dive record"),
    ("verify_usb", "Verify saved files"),
    ("flush", "Flush to disk"),
)


@dataclass
class ProcessingStep:
    """One unit of post-dive work, as reported to the UI."""

    key: str
    label: str
    status: str = "pending"  # pending | running | done | skipped | failed
    detail: str = ""


@dataclass
class ProcessingSession:
    """Tracks one in-progress (or finished) processing run."""

    session_id: str
    dive_id: str
    dive_file: str
    steps: list[ProcessingStep]
    lines: list[str] = field(default_factory=list)
    started_at: str = ""
    finished_at: str | None = None
    done: bool = False
    success: bool = False
    error: str | None = None
    # True only once every USB write has been verified and flushed, which is
    # the operator's cue that pulling the stick will not lose data.
    safe_to_remove_usb: bool = False
    # Where the dive folder was written: "usb", "internal", or None before
    # preflight has decided.
    saved_to: str | None = None
    output_dir: str | None = None

    def step(self, key: str) -> ProcessingStep:
        for s in self.steps:
            if s.key == key:
                return s
        raise KeyError(key)

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "dive_id": self.dive_id,
            "steps": [asdict(s) for s in self.steps],
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "done": self.done,
            "success": self.success,
            "error": self.error,
            "safe_to_remove_usb": self.safe_to_remove_usb,
            "saved_to": self.saved_to,
            "output_dir": self.output_dir,
        }


class StepSkipped(Exception):
    """Raised by a step that cannot run but must not fail the job."""


def _now() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _data_root() -> Path:
    from .storage import DATA_ROOT

    return Path(DATA_ROOT)


def _write_record_atomic(dive_file: Path, record: dict) -> None:
    """Persist a dive record without leaving a truncated file behind."""
    write_json_atomic(dive_file, record)


def _persist_progress(dive_file: Path, session: "ProcessingSession") -> None:
    """Save step progress so a run killed mid-way shows where it stopped.

    Re-reads the record rather than writing the job's copy, because some steps
    write fields of their own to the record on disk.
    """
    try:
        record = json.loads(dive_file.read_text())
        record["processing_steps"] = [asdict(s) for s in session.steps]
        write_json_atomic(dive_file, record)
    except Exception as e:
        logger.warning("Could not save processing progress for %s: %s", dive_file.name, e)


_INTERRUPTED_ERROR = "Interrupted: DORIS restarted during processing; run it again"


def recover_interrupted_runs(dives_dir: Path) -> list[str]:
    """Mark records left ``running`` by a previous process as ``failed``.

    Only one job runs at a time and none survive a restart, so any record still
    ``running`` at startup was cut off, and would otherwise show as processing
    forever with no way to retry it.  Call this before any job can start.
    """
    recovered: list[str] = []
    if not dives_dir.is_dir():
        return recovered
    for dive_file in sorted(dives_dir.glob("dive_*.json")):
        try:
            record = json.loads(dive_file.read_text())
        except Exception:
            continue
        if record.get("processing_state") != "running":
            continue
        record["processing_state"] = "failed"
        record["processing_error"] = _INTERRUPTED_ERROR
        for step in record.get("processing_steps") or []:
            if step.get("status") == "running":
                step["status"] = "failed"
                step["detail"] = "interrupted"
        try:
            write_json_atomic(dive_file, record)
        except Exception as e:
            logger.warning("Could not recover %s: %s", dive_file.name, e)
            continue
        recovered.append(dive_file.stem)
    return recovered


async def quiesce_dive(
    stamp: str | None = None, bottom_mode: int | None = None
) -> dict:
    """Close out a finished dive cheaply, leaving it ready to be processed.

    Stops the recorder so the trailing video segment is complete on disk, then
    marks the dive ``completed`` and its processing ``pending``.  Deliberately
    does no ffmpeg, no USB writes, and no telemetry parsing: the AGT may be
    waiting on this before it cuts payload power, so long-running work here
    would both drain the surface battery and risk being killed mid-write.

    Also records the dive stamp and bottom mode, which are only knowable now --
    the recorder's stamp is cleared for the next dive and ``DORIS_BTM_CMOD`` can
    change before anyone gets round to processing this dive.

    Safe to call repeatedly. The shutdown handshake calls it after the AGT's
    powered surface-logging dwell and before acknowledging.
    """
    data_root = _data_root()
    dives_dir = data_root / "dives"
    mission_state_path = data_root / "mission_state.json"
    resolved_stamp = stamp or _recorder_base_stamp()
    terminal_dive_file = (
        find_unstamped_dive_for_recording(dives_dir, resolved_stamp)
        if resolved_stamp
        else None
    )

    # Snapshot the camera's final settings while the payload is still powered
    # (the AGT waits on this before cutting power).  Done before the dive record
    # is closed so it attaches to the still-active record.  Short timeout and
    # best-effort: the camera may already be powering down, and this must never
    # stall the AGT handshake.
    try:
        from .camera_presets import record_camera_sample

        await record_camera_sample(
            "recovery",
            dives_dir=dives_dir,
            dive_file=terminal_dive_file,
            include_error_sample=False,
            timeout=3.0,
        )
    except Exception as e:
        logger.warning("Quiesce: camera recovery sample failed: %s", e)

    # Closing the dive record matters more than stopping the recorder: the AGT
    # will not acknowledge until this returns, so a recorder problem must not
    # take the rest of the quiesce down with it.
    stopped = False
    try:
        from . import ip_camera_recorder as iprec

        if iprec.is_recording():
            await iprec.stop_recording()
            stopped = True
    except Exception as e:
        logger.warning("Quiesce: stopping IP camera recorder failed: %s", e)

    dive_file: Path | None = None
    try:
        dive_file = update_active_dive_record(dives_dir, "completed")
    except Exception as e:
        logger.warning("Quiesce: failed to close dive record: %s", e)

    if dive_file is None:
        dive_file = terminal_dive_file
    if dive_file is not None:
        try:
            record = json.loads(dive_file.read_text())
            if resolved_stamp:
                record["dive_stamp"] = resolved_stamp
            if bottom_mode is None:
                camera_type = (
                    record.get("configuration_snapshot", {})
                    .get("bottom", {})
                    .get("camera", {})
                    .get("camera_type")
                )
                bottom_mode = {
                    "continuous-video": 1,
                    "video-interval": 2,
                    "timelapse": 3,
                }.get(camera_type)
            if bottom_mode is not None:
                record["bottom_mode"] = bottom_mode
            record.setdefault("processing_state", "pending")
            write_json_atomic(dive_file, record)
        except Exception as e:
            logger.warning("Quiesce: failed to annotate dive record: %s", e)

    try:
        set_mission_terminal_status(mission_state_path, "completed")
    except Exception as e:
        logger.warning("Quiesce: failed to set mission state: %s", e)

    logger.info(
        "Quiesce complete (dive=%s stamp=%s recorder_stopped=%s)",
        dive_file.name if dive_file else "none", resolved_stamp, stopped,
    )
    return {
        "success": True,
        "dive_file": dive_file.name if dive_file else None,
        "dive_stamp": resolved_stamp,
        "bottom_mode": bottom_mode,
        "recorder_stopped": stopped,
        "processing_state": "pending" if dive_file else None,
        "message": "Dive quiesced; run Process Dive to build videos and exports",
    }


def _copy_verified(src: Path, dest: Path) -> int:
    """Copy one file and confirm the destination matches. Returns bytes copied.

    Writes to a ``.part`` sidecar and renames, so an interrupted copy can never
    be mistaken for a complete one, and fsyncs before the rename so the bytes
    are on the stick rather than in the page cache when we report success.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    written = 0
    try:
        with open(src, "rb") as reader, open(tmp, "wb") as writer:
            while chunk := reader.read(1024 * 1024):
                writer.write(chunk)
                written += len(chunk)
            writer.flush()
            os.fsync(writer.fileno())
        shutil.copystat(src, tmp)
        expected = src.stat().st_size
        landed = tmp.stat().st_size
        if written != expected or landed != expected:
            raise OSError(
                f"{src.name}: copied {written} bytes and {landed} landed, "
                f"expected {expected}"
            )
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, dest)
    return written


def _same_filesystem(a: Path, b: Path) -> bool:
    try:
        return a.stat().st_dev == b.stat().st_dev
    except OSError:
        return False


def _existing_ancestor(path: Path) -> Path:
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def _require_room(path: Path, needed_mb: float, what: str) -> None:
    """Fail preflight if ``path``'s filesystem cannot take ``needed_mb`` more.

    On the vehicle's own disk the headroom is the system reserve, so
    processing can never fill the SD card BlueOS runs from.
    """
    if needed_mb <= 0:
        return
    existing = _existing_ancestor(path)
    try:
        st = os.statvfs(existing)
    except (OSError, AttributeError):
        return
    free_mb = (st.f_bavail * st.f_frsize) / (1024 * 1024)
    on_vehicle = _same_filesystem(existing, _existing_ancestor(_data_root()))
    headroom = float(settings.internal_min_free_mb) if on_vehicle else _USB_HEADROOM_MB
    if needed_mb + headroom > free_mb:
        where = "The vehicle" if on_vehicle else "USB"
        raise RuntimeError(
            f"{where} has {free_mb:.0f} MB free but {what} needs about "
            f"{needed_mb:.0f} MB plus {headroom:.0f} MB headroom"
        )


def _transfer(src: Path, dest: Path, move: bool) -> int:
    """Move ``src`` to ``dest`` with a rename, or copy it. Returns its size.

    A rename only happens within one filesystem, where it is atomic, so the
    file is never in two places or half in one.
    """
    if not move:
        return _copy_verified(src, dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    size = src.stat().st_size
    os.replace(src, dest)
    return size


def _note_copy(ctx: dict, dest: Path, expected: int | None = None) -> None:
    """Register a file for the USB verification step.

    ``expected`` is the source size where we have one, so verification can
    catch a truncated copy.  Files another service produced directly on the
    stick have no source to compare against and are only checked for presence.
    """
    ctx["copied"].append((dest, expected))


def _recorder_base_stamp() -> str | None:
    """The recorder's current dive stamp, or None if it is unavailable.

    Quiesce persists the stamp on the dive record, so processing only consults
    the recorder for dives that predate that.  The recorder pulls in GStreamer
    bindings, which need not be present just to read a fallback value.
    """
    try:
        from . import ip_camera_recorder as iprec
    except Exception as e:
        logger.info("Recorder unavailable for stamp lookup: %s", e)
        return None
    try:
        return iprec.last_base_stamp()
    except Exception:
        return None


def _dir_bytes(root: Path, patterns: tuple[str, ...]) -> int:
    total = 0
    for pattern in patterns:
        for path in root.rglob(pattern):
            try:
                if path.is_file():
                    total += path.stat().st_size
            except OSError:
                continue
    return total


def _resolve_dive_dir(stamp: str | None) -> Path | None:
    """Locate this dive's ``dive_<stamp>/`` folder across all recording roots.

    The recorder writes each dive into ``DORIS/Unprocessed/dive_<stamp>/`` on
    the stick when one is mounted and on the vehicle otherwise (see
    ``usb_layout.recording_root``).  Every root is checked, plus the
    ``userdata/ipcam_recordings`` folders older builds used, so a stick
    inserted or pulled between recording and processing still resolves as long
    as the segments survive somewhere.  Whichever candidate actually holds
    content wins over a bare, freshly-created directory.
    """
    if not stamp:
        return None

    fallback: Path | None = None
    for base in usb_layout.recording_bases():
        cand = base / f"dive_{stamp}"
        if not cand.is_dir():
            continue
        if any(cand.iterdir()):
            return cand
        if fallback is None:
            fallback = cand
    return fallback


_RECORDING_DIR_RE = re.compile(r"^dive_(\d{8}_\d{6})$")


def _next_dive_start(dive_file: Path) -> datetime | None:
    """Start time of the earliest dive record numbered after ``dive_file``."""
    match = re.match(r"^dive_(\d{4})$", dive_file.stem)
    if match is None:
        return None
    num = int(match.group(1))
    starts: list[datetime] = []
    for other in dive_file.parent.glob("dive_*.json"):
        other_match = re.match(r"^dive_(\d{4})$", other.stem)
        if other_match is None or int(other_match.group(1)) <= num:
            continue
        try:
            started = _parse_iso(json.loads(other.read_text()).get("started_at"))
        except (OSError, ValueError):
            continue
        if started is not None:
            starts.append(started)
    return min(starts) if starts else None


def _infer_dive_stamp(record: dict, until: datetime | None = None) -> str | None:
    """Recover a missing stamp from the first recording made during the dive.

    The search runs from the dive's start to ``until`` (the next dive's start,
    or now), not to ``ended_at``: a record can be closed before the vehicle
    actually dives, e.g. after a transport power cycle, and its footage then
    starts hours after the recorded end.
    """
    started = _parse_iso(record.get("started_at"))
    if started is None:
        return None
    ended = until or datetime.now(tz=timezone.utc)

    matches: list[tuple[datetime, str]] = []
    seen: set[str] = set()
    for base in usb_layout.recording_bases():
        if not base.is_dir():
            continue
        for candidate in base.iterdir():
            match = _RECORDING_DIR_RE.match(candidate.name)
            if not match or not candidate.is_dir():
                continue
            stamp = match.group(1)
            if stamp in seen:
                continue
            seen.add(stamp)
            try:
                recorded_at = datetime.strptime(
                    stamp, "%Y%m%d_%H%M%S"
                ).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if started <= recorded_at <= ended:
                matches.append((recorded_at, stamp))

    if not matches:
        return None
    matches.sort()
    return matches[0][1]


class DiveProcessingService:
    """Runs one post-dive processing job at a time."""

    def __init__(self) -> None:
        self._sessions: dict[str, ProcessingSession] = {}
        self._active_id: str | None = None

    # ── session management ────────────────────────────────────────────────

    def get_session(self, session_id: str) -> ProcessingSession | None:
        return self._sessions.get(session_id)

    def active_session(self) -> ProcessingSession | None:
        if self._active_id is None:
            return None
        return self._sessions.get(self._active_id)

    def start(self, dive_file: Path) -> str:
        """Queue a processing run. Raises RuntimeError if one is in flight."""
        active = self.active_session()
        if active is not None and not active.done:
            raise RuntimeError(
                f"Already processing {active.dive_id}; wait for it to finish"
            )

        session_id = uuid.uuid4().hex[:12]
        session = ProcessingSession(
            session_id=session_id,
            dive_id=dive_file.stem,
            dive_file=str(dive_file),
            steps=[ProcessingStep(key=k, label=lbl) for k, lbl in _STEP_LABELS],
            started_at=_now(),
        )
        self._sessions[session_id] = session
        self._active_id = session_id
        asyncio.get_event_loop().create_task(self._run(session, dive_file))
        return session_id

    # ── progress reporting ────────────────────────────────────────────────

    def _log(self, session: ProcessingSession, message: str) -> None:
        session.lines.append(message)
        logger.info("PROCESS[%s] %s", session.dive_id, message)

    # ── the job ───────────────────────────────────────────────────────────

    async def _run(self, session: ProcessingSession, dive_file: Path) -> None:
        record: dict = {}
        try:
            record = json.loads(dive_file.read_text())
        except Exception as e:
            session.error = f"Cannot read {dive_file.name}: {e}"
            session.step("preflight").status = "failed"
            session.step("preflight").detail = session.error
            self._log(session, session.error)
            session.done = True
            session.finished_at = _now()
            return

        record["processing_state"] = "running"
        record["processing_session_id"] = session.session_id
        record["processing_started_at"] = session.started_at
        record.pop("processing_error", None)
        try:
            _write_record_atomic(dive_file, record)
        except Exception as e:
            logger.warning("Could not mark %s as processing: %s", dive_file.name, e)

        ctx: dict = {"record": record, "dive_file": dive_file, "copied": []}
        handlers = {
            "preflight": self._step_preflight,
            "transfer": self._step_transfer,
            "video": self._step_video,
            "verify_video": self._step_verify_video,
            "logs": self._step_logs,
            "radcam": self._step_radcam,
            "binlogs": self._step_binlogs,
            "mcap": self._step_mcap,
            "csv": self._step_csv,
            "media": self._step_media,
            "record": self._step_record,
            "verify_usb": self._step_verify_usb,
            "flush": self._step_flush,
        }

        failed = False
        for step in session.steps:
            if failed:
                step.status = "skipped"
                step.detail = "earlier step failed"
                continue
            step.status = "running"
            _persist_progress(dive_file, session)
            try:
                detail = await handlers[step.key](session, ctx)
                step.status = "done"
                step.detail = detail or ""
                self._log(session, f"{step.label}: done ({step.detail})")
            except StepSkipped as skip:
                step.status = "skipped"
                step.detail = str(skip)
                self._log(session, f"{step.label}: skipped ({skip})")
            except Exception as e:
                logger.exception("PROCESS[%s] %s failed", session.dive_id, step.key)
                step.status = "failed"
                step.detail = str(e)
                session.error = f"{step.label}: {e}"
                self._log(session, f"{step.label}: FAILED ({e})")
                failed = True

        session.success = not failed
        session.done = True
        session.finished_at = _now()
        # Only claim the stick is safe to pull if the flush actually ran.
        session.safe_to_remove_usb = (
            session.success
            and bool(ctx.get("on_usb"))
            and session.step("flush").status == "done"
        )

        record = ctx["record"]
        record["processing_state"] = "complete" if session.success else "failed"
        if session.output_dir:
            record["output_dir"] = session.output_dir
            record["saved_to"] = session.saved_to
        record["processing_finished_at"] = session.finished_at
        record["processing_steps"] = [asdict(s) for s in session.steps]
        if session.error:
            record["processing_error"] = session.error
        try:
            _write_record_atomic(dive_file, record)
        except Exception as e:
            logger.warning("Could not persist processing result: %s", e)

        self._log(
            session,
            "Processing complete" if session.success else "Processing failed",
        )

    # ── steps ─────────────────────────────────────────────────────────────

    async def _step_preflight(self, session: ProcessingSession, ctx: dict) -> str:
        record = ctx["record"]
        if record.get("status") == "active":
            raise RuntimeError(
                "Dive is still active; stop or finalize it before processing"
            )

        stamp = (
            record.get("dive_stamp")
            or _recorder_base_stamp()
            or _infer_dive_stamp(record, _next_dive_start(ctx["dive_file"]))
        )
        if stamp and not record.get("dive_stamp"):
            record["dive_stamp"] = stamp
            write_json_atomic(Path(session.dive_file), record)
            self._log(session, f"Recovered dive stamp from recording folder: {stamp}")
        if not stamp:
            self._log(session, "No dive stamp on record; video steps will skip")
        ctx["stamp"] = stamp
        ctx["bottom_mode"] = record.get("bottom_mode")

        dive_dir = _resolve_dive_dir(stamp)
        ctx["dive_dir"] = dive_dir

        folder = usb_layout.bundle_dir_name(record, ctx["dive_file"])
        root, on_usb = usb_layout.active_root()
        bundle_dir = root / folder
        ctx["bundle_dir"] = bundle_dir
        ctx["on_usb"] = on_usb
        ctx["slug"] = binlog.slug_for_dive(record, ctx["dive_file"])
        session.saved_to = "usb" if on_usb else "internal"
        session.output_dir = str(bundle_dir)

        saved_on_vehicle = usb_layout.internal_root() / folder
        ctx["transfer_source"] = (
            saved_on_vehicle if on_usb and saved_on_vehicle.is_dir() else None
        )

        # The MP4s are built beside the segments, which are kept until the
        # MP4s verify, so the workspace needs about the segments' size again.
        # Anything that is copied rather than moved needs its full size on
        # the destination.
        mb = 1024 * 1024
        if dive_dir is not None:
            _require_room(dive_dir, _dir_bytes(dive_dir, ("*.ts",)) / mb, "building the videos")
            if not _same_filesystem(dive_dir, _existing_ancestor(bundle_dir)):
                media_mb = _dir_bytes(dive_dir, ("*.ts", "*.mp4", "*.jpg")) / mb
                _require_room(bundle_dir, media_mb, "this dive")
        if ctx["transfer_source"] is not None:
            _require_room(
                bundle_dir, _dir_bytes(ctx["transfer_source"], ("*",)) / mb,
                "the dive saved on the vehicle",
            )

        if on_usb:
            return f"saving to USB at {bundle_dir}"
        self._log(session, "No USB stick mounted; saving the dive on the vehicle")
        return f"no USB stick; saving on the vehicle at {bundle_dir}"

    async def _step_transfer(self, session: ProcessingSession, ctx: dict) -> str:
        src: Path | None = ctx.get("transfer_source")
        if src is None:
            if not ctx.get("on_usb"):
                raise StepSkipped("no USB stick")
            raise StepSkipped("nothing saved on the vehicle for this dive")
        dest: Path = ctx["bundle_dir"]

        def _copy() -> int:
            count = 0
            for path in sorted(src.rglob("*")):
                if not path.is_file() or _OS_JUNK_RE.match(path.name):
                    continue
                target = dest / path.relative_to(src)
                _note_copy(ctx, target, _copy_verified(path, target))
                count += 1
            return count

        count = await asyncio.to_thread(_copy)
        # Removed only after the verify step has checked every copy.
        ctx["release_transfer_source"] = True
        return f"{count} file(s) copied from the vehicle"

    async def _step_video(self, session: ProcessingSession, ctx: dict) -> str:
        from .dive_finalize import finalize_dive

        if not ctx.get("stamp"):
            raise StepSkipped("no dive stamp")

        self._log(session, "Building per-phase MP4s (this can take a while)")
        dive_dir: Path | None = ctx.get("dive_dir")
        manifest = await finalize_dive(
            stamp=ctx["stamp"],
            bottom_mode=ctx.get("bottom_mode"),
            delete_sources=False,
            rec_root=dive_dir.parent if dive_dir is not None else None,
        )
        ctx["manifest"] = manifest
        if manifest.get("reason") in ("no_stamp", "no_recordings_dir"):
            raise StepSkipped(manifest.get("message", manifest["reason"]))

        phases = manifest.get("phases", [])
        outputs = [
            Path(p["output"])
            for p in phases
            if p.get("output") and p.get("success", True)
        ]
        ctx["video_outputs"] = outputs
        ctx["pending_deletions"] = [
            Path(p) for p in manifest.get("pending_deletions", [])
        ]
        return f"{len(outputs)} video(s) from {len(ctx['pending_deletions'])} segment(s)"

    async def _step_verify_video(self, session: ProcessingSession, ctx: dict) -> str:
        outputs: list[Path] = ctx.get("video_outputs") or []
        pending: list[Path] = ctx.get("pending_deletions") or []
        if not outputs and not pending:
            raise StepSkipped("no videos produced")

        for out in outputs:
            if not out.exists():
                raise RuntimeError(f"{out.name} is missing")
            if out.stat().st_size == 0:
                raise RuntimeError(f"{out.name} is empty")

        # The MP4s are real, so the segments they were built from are now
        # redundant.  This is the only irreversible step in the job.
        removed = 0
        for src in pending:
            try:
                src.unlink()
                removed += 1
            except FileNotFoundError:
                continue
            except OSError as e:
                logger.warning("Could not remove segment %s: %s", src, e)
        return f"{len(outputs)} video(s) verified, {removed} segment(s) released"

    async def _step_logs(self, session: ProcessingSession, ctx: dict) -> str:
        from .dive_finalize import _copy_diagnostic_logs

        dest = ctx["bundle_dir"] / usb_layout.SYSTEM_LOGS
        result = await asyncio.to_thread(
            lambda: _copy_diagnostic_logs(dest, dest, by_kind=True)
        )
        copied = result.get("copied", [])
        return f"{len(copied)} vehicle log file(s) in {dest}"

    async def _step_radcam(self, session: ProcessingSession, ctx: dict) -> str:
        record = ctx["record"]
        start = _parse_iso(record.get("started_at"))
        end = _parse_iso(record.get("ended_at")) or datetime.now(tz=timezone.utc)
        if start is None:
            raise StepSkipped("dive has no start time to match sessions against")
        start -= _RADCAM_WINDOW_PAD
        end += _RADCAM_WINDOW_PAD

        dest = ctx["bundle_dir"] / usb_layout.SYSTEM_LOGS / usb_layout.CAMERA / "radcam_spy"
        names = await self._collect_radcam_from_mount(start, end, dest)
        source = "mount"
        if names is None:
            names = await self._collect_radcam_over_http(start, end, dest)
            source = "http"
        if names is None:
            raise StepSkipped(
                "RadCam Spy logs are neither mounted nor reachable over HTTP"
            )
        if not names:
            raise StepSkipped("no RadCam Spy sessions overlap this dive")
        for name in names:
            _note_copy(ctx, dest / name)
        return f"{len(names)} session log(s) via {source}"

    async def _collect_radcam_from_mount(
        self, start: datetime, end: datetime, dest: Path
    ) -> list[str] | None:
        """Copy overlapping session logs from the read-only bind mount.

        Returns None when the mount is absent, so the caller can fall back to
        the extension's HTTP API.
        """
        logs_dir = Path(settings.radcam_spy_logs_dir)
        if not logs_dir.is_dir():
            return None

        def _copy() -> list[str]:
            names: list[str] = []
            for src in sorted(logs_dir.glob("radcam_*.ndjson")):
                try:
                    stat = src.stat()
                except OSError:
                    continue
                # The extension leaves a zero-byte file behind for a session it
                # opened but never wrote to.  Nothing to carry, and an empty
                # file on the stick is indistinguishable from a failed copy.
                if stat.st_size == 0:
                    continue
                session_end = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
                session_start = (
                    _radcam_stamp_from_name(src.name) or session_end
                )
                if session_start > end or session_end < start:
                    continue
                _copy_verified(src, dest / src.name)
                names.append(src.name)
            return names

        return await asyncio.to_thread(_copy)

    async def _collect_radcam_over_http(
        self, start: datetime, end: datetime, dest: Path
    ) -> list[str] | None:
        """Download overlapping session logs from the RadCam Spy extension.

        Only works while that extension is running; returns None if it cannot
        be reached.
        """
        base = blueos_services.radcam_spy
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                listing = await client.get(f"{base}/api/logs")
                listing.raise_for_status()
                entries = listing.json().get("logs", [])

                names: list[str] = []
                dest.mkdir(parents=True, exist_ok=True)
                for entry in entries:
                    name = entry.get("name")
                    if not isinstance(name, str) or not name.endswith(".ndjson"):
                        continue
                    session_start = _radcam_stamp_from_name(name)
                    modified = _parse_iso(entry.get("modified")) or _epoch_to_dt(
                        entry.get("mtime")
                    )
                    session_end = modified or session_start
                    if session_start is None and session_end is None:
                        continue
                    lo = session_start or session_end
                    hi = session_end or session_start
                    if lo > end or hi < start:
                        continue
                    body = await client.get(f"{base}/api/logs/{name}/download")
                    body.raise_for_status()
                    if not body.content:
                        continue
                    tmp = dest / f"{name}.part"
                    tmp.write_bytes(body.content)
                    os.replace(tmp, dest / name)
                    names.append(name)
                return names
        except Exception as e:
            logger.info("RadCam Spy HTTP collection unavailable: %s", e)
            return None

    async def _step_binlogs(self, session: ProcessingSession, ctx: dict) -> str:
        dest = ctx["bundle_dir"] / usb_layout.SYSTEM_LOGS / usb_layout.AUTOPILOT
        result = await binlog.archive_dive_bin_logs(ctx["dive_file"], dest_dir=dest)
        status = result.get("status")
        if status == "no_match":
            raise StepSkipped("no autopilot logs matched this dive")
        if status == "error":
            raise RuntimeError(result.get("error", "archive failed"))
        files = result.get("files", [])
        for path in files:
            _note_copy(ctx, Path(path))
        return f"{len(files)} autopilot log(s) copied"

    async def _step_mcap(self, session: ProcessingSession, ctx: dict) -> str:
        from .binlog import wait_until_quiescent
        from .mcap_telemetry import map_dive_stem_to_largest_mcap
        from .storage import _load_dive_windows

        data_root = _data_root()
        windows = _load_dive_windows(data_root)
        mcap_map = map_dive_stem_to_largest_mcap(data_root, windows)
        mcap_path = mcap_map.get(ctx["dive_file"].stem)
        if mcap_path is None:
            raise StepSkipped("no telemetry log matched this dive")

        # The recorder may still be flushing; copying a file mid-write would
        # produce a stick that looks complete but holds a truncated log.
        try:
            await wait_until_quiescent(mcap_path)
        except Exception as e:
            logger.info("MCAP quiescence wait failed for %s: %s", mcap_path, e)

        dest = (
            ctx["bundle_dir"] / usb_layout.SYSTEM_LOGS / usb_layout.TELEMETRY / mcap_path.name
        )
        written = await asyncio.to_thread(_copy_verified, mcap_path, dest)
        _note_copy(ctx, dest, written)
        ctx["record"]["mcap_usb_file"] = str(dest)
        return f"{mcap_path.name} ({written / (1024 * 1024):.1f} MB)"

    async def _step_csv(self, session: ProcessingSession, ctx: dict) -> str:
        result = await dive_csv_export.export_dive_csv_to_usb(
            ctx["dive_file"], dest_dir=ctx["bundle_dir"]
        )
        status = result.get("status")
        if status == "error":
            raise RuntimeError(result.get("error", "export failed"))
        # The export enriches the dive record on disk (measured max depth, end
        # position); reload so later steps persist those fields rather than
        # overwriting them from our stale copy.
        try:
            ctx["record"] = json.loads(ctx["dive_file"].read_text())
        except Exception as e:
            logger.warning("Could not reload dive record after CSV export: %s", e)
        if result.get("file"):
            _note_copy(ctx, Path(result["file"]))
        return f"{result.get('rows', 0)} row(s) exported"

    async def _step_media(self, session: ProcessingSession, ctx: dict) -> str:
        bundle_dir: Path = ctx["bundle_dir"]
        dive_dir: Path | None = ctx.get("dive_dir")
        if dive_dir is None:
            raise StepSkipped("no dive recording folder")
        camera_dir = bundle_dir / usb_layout.SYSTEM_LOGS / usb_layout.CAMERA

        def _copy_media() -> tuple[int, int]:
            # A workspace on the same disk as the dive folder is moved rather
            # than copied, so each video lives in one place.  Copies from the
            # vehicle to a stick are removed once the verify step has checked
            # them.
            bundle_dir.mkdir(parents=True, exist_ok=True)
            move = _same_filesystem(dive_dir, bundle_dir)

            def _place(src: Path, dest: Path) -> None:
                _note_copy(ctx, dest, _transfer(src, dest, move))

            # Science outputs sit at the top of the dive folder.
            videos = 0
            photos = 0
            for src in sorted(dive_dir.glob("*.mp4")):
                if _OS_JUNK_RE.match(src.name):
                    continue
                _place(src, bundle_dir / usb_layout.science_name(src.name))
                videos += 1
            for src in sorted(dive_dir.rglob("*.jpg")):
                if _OS_JUNK_RE.match(src.name):
                    continue
                _place(src, bundle_dir / usb_layout.science_name(src.name))
                photos += 1
            stream = dive_dir / "stream_log.jsonl"
            if stream.is_file():
                _place(stream, camera_dir / stream.name)
            logs_dir = dive_dir / "logs"
            if logs_dir.is_dir():
                for src in sorted(logs_dir.rglob("*")):
                    if not src.is_file() or _is_vehicle_log(src):
                        continue
                    _place(src, camera_dir / src.relative_to(logs_dir))
            return videos, photos

        videos, photos = await asyncio.to_thread(_copy_media)
        if not videos and not photos:
            raise StepSkipped("no videos or photos to copy")
        return f"{videos} video(s), {photos} photo(s)"

    async def _step_record(self, session: ProcessingSession, ctx: dict) -> str:
        dive_dir: Path | None = ctx.get("dive_dir")
        record_dir: Path = ctx["bundle_dir"] / usb_layout.SYSTEM_LOGS / usb_layout.DIVE_RECORD
        dive_file: Path = ctx["dive_file"]

        def _copy_record() -> int:
            count = 0
            written = _copy_verified(dive_file, record_dir / dive_file.name)
            _note_copy(ctx, record_dir / dive_file.name, written)
            count += 1
            if dive_dir is not None:
                for manifest in sorted(dive_dir.glob("*_manifest.json")):
                    written = _copy_verified(manifest, record_dir / manifest.name)
                    _note_copy(ctx, record_dir / manifest.name, written)
                    count += 1
            return count

        copied = await asyncio.to_thread(_copy_record)
        return f"{copied} file(s) copied"

    async def _step_verify_usb(self, session: ProcessingSession, ctx: dict) -> str:
        copied: list[tuple[Path, int | None]] = ctx.get("copied") or []
        if not copied:
            raise StepSkipped("nothing was saved")
        where = "on USB" if ctx.get("on_usb") else "on the vehicle"

        def _verify() -> int:
            missing = [dest for dest, _ in copied if not dest.exists()]
            if missing:
                names = ", ".join(p.name for p in missing[:5])
                raise OSError(f"{len(missing)} file(s) missing {where}: {names}")
            # Compare against the source size rather than flagging anything
            # empty: a log the source system left empty is not a bad copy, and
            # failing here would discard an otherwise complete bundle.
            truncated = [
                dest
                for dest, expected in copied
                if expected is not None and dest.stat().st_size != expected
            ]
            if truncated:
                names = ", ".join(p.name for p in truncated[:5])
                raise OSError(f"{len(truncated)} truncated file(s) {where}: {names}")
            return len(copied)

        count = await asyncio.to_thread(_verify)
        detail = f"{count} file(s) present and complete"
        released = await asyncio.to_thread(_release_copied_working_dir, ctx)
        if released:
            detail += f"; removed recording workspace {released}"
        if ctx.get("release_transfer_source"):
            moved = await asyncio.to_thread(_release_transferred_bundle, ctx)
            if moved:
                detail += f"; removed {moved} from the vehicle"
        return detail

    async def _step_flush(self, session: ProcessingSession, ctx: dict) -> str:
        await asyncio.to_thread(os.sync)
        if ctx.get("on_usb"):
            return "USB flushed; safe to remove"
        return (
            f"saved on the vehicle at {ctx['bundle_dir']}; insert a flash drive "
            "and process again to move it there"
        )


def _radcam_stamp_from_name(name: str) -> datetime | None:
    """Parse the session start out of a RadCam Spy log filename."""
    match = _RADCAM_LOG_RE.match(name)
    if match is None:
        return None
    raw = f"{match.group('date')}{match.group('time')}"
    try:
        return datetime.strptime(raw, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _epoch_to_dt(value: object) -> datetime | None:
    if not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


dive_processing_service = DiveProcessingService()
