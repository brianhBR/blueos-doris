"""Tests for deferred post-dive processing and the cheap recovery quiesce."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from doris.services import dive_processing as module
from doris.services.dive_processing import (
    DiveProcessingService,
    StepSkipped,
    _copy_verified,
    _infer_dive_stamp,
    _radcam_stamp_from_name,
    _release_copied_working_dir,
    _resolve_dive_dir,
    quiesce_dive,
)
from doris.services.dive_records import (
    attach_stamp_to_active_dive,
    set_mission_terminal_status,
    update_active_dive_record,
)


def _set_mtime(path: Path, when: datetime) -> None:
    import os

    stamp = when.timestamp()
    os.utime(path, (stamp, stamp))


def _write_dive(dives_dir: Path, num: int, **fields) -> Path:
    dives_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "dive_name": f"dive {num}",
        "status": "active",
        "started_at": "2026-07-27T10:00:00+00:00",
    }
    record.update(fields)
    path = dives_dir / f"dive_{num:04d}.json"
    path.write_text(json.dumps(record))
    return path


# ── quiesce ───────────────────────────────────────────────────────────────


def test_quiesce_closes_the_dive_and_marks_it_pending(tmp_path, monkeypatch):
    """Recovery must leave a completed dive that is queued for processing."""
    dives = tmp_path / "dives"
    dive_file = _write_dive(dives, 7)
    (tmp_path / "mission_state.json").write_text(json.dumps({"status": "active"}))

    monkeypatch.setattr(module, "_data_root", lambda: tmp_path)
    recorder = _FakeRecorder(recording=True)
    monkeypatch.setitem(
        __import__("sys").modules, "doris.services.ip_camera_recorder", recorder
    )

    result = asyncio.run(quiesce_dive(stamp="20260727_100000", bottom_mode=2))

    assert result["success"] is True
    assert result["dive_file"] == "dive_0007.json"
    assert result["recorder_stopped"] is True
    assert recorder.stopped is True

    record = json.loads(dive_file.read_text())
    assert record["status"] == "completed"
    assert record["processing_state"] == "pending"
    assert record["dive_stamp"] == "20260727_100000"
    assert record["bottom_mode"] == 2
    assert record["ended_at"]

    mission = json.loads((tmp_path / "mission_state.json").read_text())
    assert mission["status"] == "completed"


def test_quiesce_does_no_heavy_work(tmp_path, monkeypatch):
    """The AGT waits on quiesce before cutting power, so ffmpeg must not run."""
    dives = tmp_path / "dives"
    _write_dive(dives, 1)
    monkeypatch.setattr(module, "_data_root", lambda: tmp_path)
    monkeypatch.setitem(
        __import__("sys").modules,
        "doris.services.ip_camera_recorder",
        _FakeRecorder(recording=False),
    )

    def _explode(*args, **kwargs):
        raise AssertionError("quiesce must not invoke post-processing")

    monkeypatch.setattr(module.binlog, "archive_dive_bin_logs", _explode)
    monkeypatch.setattr(module.dive_csv_export, "export_dive_csv_to_usb", _explode)

    result = asyncio.run(quiesce_dive())
    assert result["success"] is True


def test_quiesce_recovers_bottom_mode_from_dive_snapshot(tmp_path, monkeypatch):
    dives = tmp_path / "dives"
    dive_file = _write_dive(
        dives,
        2,
        configuration_snapshot={
            "bottom": {"camera": {"camera_type": "video-interval"}}
        },
    )
    monkeypatch.setattr(module, "_data_root", lambda: tmp_path)
    monkeypatch.setitem(
        __import__("sys").modules,
        "doris.services.ip_camera_recorder",
        _FakeRecorder(recording=False),
    )

    result = asyncio.run(quiesce_dive())

    assert result["bottom_mode"] == 2
    assert json.loads(dive_file.read_text())["bottom_mode"] == 2


def test_quiesce_is_idempotent(tmp_path, monkeypatch):
    """Repeated shutdown requests cannot rewrite a completed dive."""
    dives = tmp_path / "dives"
    dive_file = _write_dive(dives, 3)
    monkeypatch.setattr(module, "_data_root", lambda: tmp_path)
    monkeypatch.setitem(
        __import__("sys").modules,
        "doris.services.ip_camera_recorder",
        _FakeRecorder(recording=False),
    )

    first = asyncio.run(quiesce_dive(stamp="20260727_120000"))
    ended_at = json.loads(dive_file.read_text())["ended_at"]
    second = asyncio.run(quiesce_dive(stamp="20260727_120000"))

    assert first["dive_file"] == "dive_0003.json"
    # Nothing is left active, so the second call finds no dive to close and
    # must not rewrite the first call's end time.
    assert second["dive_file"] is None
    assert json.loads(dive_file.read_text())["ended_at"] == ended_at


def test_quiesce_annotates_dive_already_completed_by_status_polling(
    tmp_path, monkeypatch
):
    """Status polling must not win a race and discard the recorder stamp."""
    dives = tmp_path / "dives"
    dive_file = _write_dive(
        dives,
        22,
        status="completed",
        ended_at="2026-07-27T10:20:00+00:00",
        processing_state="pending",
    )
    monkeypatch.setattr(module, "_data_root", lambda: tmp_path)
    monkeypatch.setitem(
        __import__("sys").modules,
        "doris.services.ip_camera_recorder",
        _FakeRecorder(recording=False),
    )

    result = asyncio.run(quiesce_dive(stamp="20260727_100929"))

    assert result["dive_file"] == "dive_0022.json"
    record = json.loads(dive_file.read_text())
    assert record["dive_stamp"] == "20260727_100929"
    assert record["status"] == "completed"


def test_update_active_dive_record_marks_processing_pending(tmp_path):
    dives = tmp_path / "dives"
    dive_file = _write_dive(dives, 2)
    assert update_active_dive_record(dives, "cancelled") == dive_file
    record = json.loads(dive_file.read_text())
    assert record["status"] == "cancelled"
    # Even an aborted dive holds recoverable data worth processing.
    assert record["processing_state"] == "pending"


def test_terminal_mission_status_is_not_overwritten(tmp_path):
    path = tmp_path / "mission_state.json"
    path.write_text(json.dumps({"status": "completed", "completed_at": "then"}))
    set_mission_terminal_status(path, "cancelled")
    assert json.loads(path.read_text())["status"] == "completed"


def test_atomic_write_leaves_no_part_file(tmp_path):
    dives = tmp_path / "dives"
    dive_file = _write_dive(dives, 4)
    update_active_dive_record(dives, "completed")
    assert list(dives.glob("*.part")) == []
    assert json.loads(dive_file.read_text())["status"] == "completed"


def test_missing_stamp_is_inferred_from_recording_folder_after_restart(
    tmp_path, monkeypatch
):
    """A power cycle must not prevent processing an otherwise intact dive."""
    sub = module.settings.ipcam_recordings_subdir.strip("/").strip()
    recording_dir = tmp_path / sub / "dive_20260727_100929"
    recording_dir.mkdir(parents=True)
    (recording_dir / "segment.ts").write_bytes(b"video")
    monkeypatch.setattr(module, "_data_root", lambda: tmp_path)
    monkeypatch.setattr(
        module.usb_storage, "get_recording_dir_if_available", lambda _sub: None
    )

    stamp = _infer_dive_stamp(
        {
            "started_at": "2026-07-27T10:00:00+00:00",
            "ended_at": "2026-07-27T10:20:00+00:00",
        }
    )

    assert stamp == "20260727_100929"


def test_stamp_is_inferred_from_recording_after_premature_close(
    tmp_path, monkeypatch
):
    """A record cancelled by a transport power cycle still finds its footage.

    The record ended at 05:28 but the vehicle crossed the depth gate and
    started recording at 07:03, after it was powered back on to deploy.
    """
    sub = module.settings.ipcam_recordings_subdir.strip("/").strip()
    (tmp_path / sub / "dive_20261209_070358").mkdir(parents=True)
    monkeypatch.setattr(module, "_data_root", lambda: tmp_path)
    monkeypatch.setattr(
        module.usb_storage, "get_recording_dir_if_available", lambda _sub: None
    )

    stamp = _infer_dive_stamp(
        {
            "started_at": "2026-12-09T05:12:26+00:00",
            "ended_at": "2026-12-09T05:28:07+00:00",
        }
    )

    assert stamp == "20261209_070358"


def test_stamp_inference_stops_at_the_next_dive(tmp_path, monkeypatch):
    """Footage recorded after the next dive started belongs to that dive."""
    sub = module.settings.ipcam_recordings_subdir.strip("/").strip()
    (tmp_path / sub / "dive_20261209_070358").mkdir(parents=True)
    monkeypatch.setattr(module, "_data_root", lambda: tmp_path)
    monkeypatch.setattr(
        module.usb_storage, "get_recording_dir_if_available", lambda _sub: None
    )
    dives = tmp_path / "dives"
    first = _write_dive(dives, 31, started_at="2026-12-09T05:12:26+00:00")
    _write_dive(dives, 32, started_at="2026-12-09T06:00:00+00:00")

    stamp = _infer_dive_stamp(
        json.loads(first.read_text()), module._next_dive_start(first)
    )

    assert stamp is None


def test_next_dive_start_ignores_earlier_dives(tmp_path):
    dives = tmp_path / "dives"
    _write_dive(dives, 30, started_at="2026-12-03T07:32:31+00:00")
    target = _write_dive(dives, 31, started_at="2026-12-09T05:12:26+00:00")

    assert module._next_dive_start(target) is None

    _write_dive(dives, 33, started_at="2026-12-11T00:00:00+00:00")
    _write_dive(dives, 32, started_at="2026-12-10T00:00:00+00:00")

    assert module._next_dive_start(target) == datetime(
        2026, 12, 10, tzinfo=timezone.utc
    )


def test_recording_start_stamps_the_active_dive(tmp_path):
    dives = tmp_path / "dives"
    _write_dive(dives, 30, status="completed")
    active = _write_dive(dives, 31)

    assert attach_stamp_to_active_dive(dives, "20261209_070358") == active
    assert json.loads(active.read_text())["dive_stamp"] == "20261209_070358"


def test_recording_start_never_replaces_a_stamp(tmp_path):
    """Each interval cycle restarts the recorder; the first stamp wins."""
    dives = tmp_path / "dives"
    active = _write_dive(dives, 31, dive_stamp="20261209_070358")

    assert attach_stamp_to_active_dive(dives, "20261209_090000") is None
    assert json.loads(active.read_text())["dive_stamp"] == "20261209_070358"


def test_recording_start_without_an_active_dive_writes_nothing(tmp_path):
    dives = tmp_path / "dives"
    closed = _write_dive(dives, 31, status="cancelled")

    assert attach_stamp_to_active_dive(dives, "20261209_070358") is None
    assert "dive_stamp" not in json.loads(closed.read_text())


# ── job runner ────────────────────────────────────────────────────────────


def test_only_one_job_runs_at_a_time(tmp_path, monkeypatch):
    dives = tmp_path / "dives"
    first = _write_dive(dives, 1, status="completed")
    second = _write_dive(dives, 2, status="completed")

    service = DiveProcessingService()
    started = asyncio.Event()

    async def _slow(session, ctx):
        started.set()
        await asyncio.sleep(0.2)
        return "ok"

    for key, _ in module._STEP_LABELS:
        monkeypatch.setattr(service, f"_step_{key}", _slow, raising=False)

    async def _scenario():
        session_id = service.start(first)
        await started.wait()
        with pytest.raises(RuntimeError, match="Already processing"):
            service.start(second)
        return session_id

    session_id = asyncio.run(_scenario())
    assert service.get_session(session_id) is not None


def test_failure_skips_remaining_steps_and_records_it(tmp_path, monkeypatch):
    dives = tmp_path / "dives"
    dive_file = _write_dive(dives, 5, status="completed")
    service = DiveProcessingService()

    async def _ok(session, ctx):
        return "fine"

    async def _boom(session, ctx):
        raise RuntimeError("USB fell out")

    for key, _ in module._STEP_LABELS:
        monkeypatch.setattr(service, f"_step_{key}", _ok, raising=False)
    monkeypatch.setattr(service, "_step_binlogs", _boom, raising=False)

    async def _scenario():
        session_id = service.start(dive_file)
        session = service.get_session(session_id)
        for _ in range(200):
            if session.done:
                break
            await asyncio.sleep(0.01)
        return session

    session = asyncio.run(_scenario())

    assert session.done is True
    assert session.success is False
    assert "USB fell out" in session.error
    assert session.step("binlogs").status == "failed"
    # Anything after the failure is skipped, not attempted.
    assert session.step("mcap").status == "skipped"
    assert session.step("flush").status == "skipped"
    # A failed run must never claim the stick is safe to pull.
    assert session.safe_to_remove_usb is False

    record = json.loads(dive_file.read_text())
    assert record["processing_state"] == "failed"
    assert "USB fell out" in record["processing_error"]


def test_skipped_steps_do_not_fail_the_job(tmp_path, monkeypatch):
    """Processing without a USB stick is still useful and must report success."""
    dives = tmp_path / "dives"
    dive_file = _write_dive(dives, 6, status="completed")
    service = DiveProcessingService()

    async def _ok(session, ctx):
        return "fine"

    async def _skip(session, ctx):
        raise StepSkipped("no USB stick")

    for key, _ in module._STEP_LABELS:
        monkeypatch.setattr(service, f"_step_{key}", _ok, raising=False)
    for key in ("binlogs", "mcap", "csv", "media", "record", "verify_usb", "flush"):
        monkeypatch.setattr(service, f"_step_{key}", _skip, raising=False)

    async def _scenario():
        session_id = service.start(dive_file)
        session = service.get_session(session_id)
        for _ in range(200):
            if session.done:
                break
            await asyncio.sleep(0.01)
        return session

    session = asyncio.run(_scenario())

    assert session.success is True
    assert session.step("video").status == "done"
    assert session.step("flush").status == "skipped"
    # The flush never ran, so the stick was never declared safe to remove.
    assert session.safe_to_remove_usb is False
    assert json.loads(dive_file.read_text())["processing_state"] == "complete"


def test_progress_is_saved_before_each_step(tmp_path, monkeypatch):
    """A run killed mid-way must leave a record showing where it stopped."""
    dives = tmp_path / "dives"
    dive_file = _write_dive(dives, 7, status="completed")
    service = DiveProcessingService()
    seen: dict = {}

    async def _ok(session, ctx):
        return "fine"

    async def _media(session, ctx):
        steps = json.loads(dive_file.read_text())["processing_steps"]
        seen.update({s["key"]: s["status"] for s in steps})
        return "fine"

    for key, _ in module._STEP_LABELS:
        monkeypatch.setattr(service, f"_step_{key}", _ok, raising=False)
    monkeypatch.setattr(service, "_step_media", _media, raising=False)

    async def _scenario():
        session = service.get_session(service.start(dive_file))
        for _ in range(200):
            if session.done:
                break
            await asyncio.sleep(0.01)
        return session

    asyncio.run(_scenario())

    assert seen["csv"] == "done"
    assert seen["media"] == "running"
    assert seen["flush"] == "pending"


def test_recover_marks_interrupted_runs_failed(tmp_path):
    dives = tmp_path / "dives"
    interrupted = _write_dive(
        dives, 8, status="completed", processing_state="running",
        processing_steps=[
            {"key": "video", "label": "v", "status": "done", "detail": ""},
            {"key": "media", "label": "m", "status": "running", "detail": ""},
        ],
    )
    finished = _write_dive(dives, 9, status="completed", processing_state="complete")

    assert module.recover_interrupted_runs(dives) == ["dive_0008"]

    record = json.loads(interrupted.read_text())
    assert record["processing_state"] == "failed"
    assert "Interrupted" in record["processing_error"]
    assert [s["status"] for s in record["processing_steps"]] == ["done", "failed"]
    assert json.loads(finished.read_text())["processing_state"] == "complete"


def test_active_dive_is_refused(tmp_path, monkeypatch):
    dives = tmp_path / "dives"
    dive_file = _write_dive(dives, 8)  # still active
    service = DiveProcessingService()

    async def _scenario():
        session_id = service.start(dive_file)
        session = service.get_session(session_id)
        for _ in range(300):
            if session.done:
                break
            await asyncio.sleep(0.01)
        return session

    monkeypatch.setattr(module, "_data_root", lambda: tmp_path)
    session = asyncio.run(_scenario())

    assert session.success is False
    assert session.step("preflight").status == "failed"
    assert "still active" in session.step("preflight").detail


def test_verify_video_keeps_segments_when_output_is_bad(tmp_path):
    """The segments are the only copy, so a bad MP4 must not release them."""
    service = DiveProcessingService()
    segment = tmp_path / "radcam_20260727_100000_on_bottom_00001.ts"
    segment.write_bytes(b"raw video")
    empty_mp4 = tmp_path / "on_bottom.mp4"
    empty_mp4.touch()

    session = module.ProcessingSession(
        session_id="t", dive_id="dive_0001", dive_file=str(tmp_path),
        steps=[module.ProcessingStep(key=k, label=v) for k, v in module._STEP_LABELS],
    )
    ctx = {"video_outputs": [empty_mp4], "pending_deletions": [segment]}

    with pytest.raises(RuntimeError, match="empty"):
        asyncio.run(service._step_verify_video(session, ctx))
    assert segment.exists()


def test_verify_video_releases_segments_once_outputs_are_good(tmp_path):
    service = DiveProcessingService()
    segment = tmp_path / "radcam_20260727_100000_on_bottom_00001.ts"
    segment.write_bytes(b"raw video")
    good_mp4 = tmp_path / "on_bottom.mp4"
    good_mp4.write_bytes(b"encoded video")

    session = module.ProcessingSession(
        session_id="t", dive_id="dive_0001", dive_file=str(tmp_path),
        steps=[module.ProcessingStep(key=k, label=v) for k, v in module._STEP_LABELS],
    )
    ctx = {"video_outputs": [good_mp4], "pending_deletions": [segment]}

    detail = asyncio.run(service._step_verify_video(session, ctx))
    assert not segment.exists()
    assert "1 segment(s) released" in detail


# ── copy verification ─────────────────────────────────────────────────────


def test_copy_verified_matches_size_and_leaves_no_part_file(tmp_path):
    src = tmp_path / "src.bin"
    src.write_bytes(b"x" * 4096)
    dest = tmp_path / "out" / "src.bin"
    assert _copy_verified(src, dest) == 4096
    assert dest.read_bytes() == b"x" * 4096
    assert list(dest.parent.glob("*.part")) == []


def test_copy_verified_rejects_a_copy_that_did_not_land(tmp_path, monkeypatch):
    """A stick that silently discarded bytes must not be reported as good."""
    src = tmp_path / "src.bin"
    src.write_bytes(b"x" * 100)
    dest = tmp_path / "out" / "src.bin"

    def _truncate_after_write(source, target):
        Path(target).write_bytes(b"x" * 40)

    monkeypatch.setattr(module.shutil, "copystat", _truncate_after_write)
    with pytest.raises(OSError, match="expected 100"):
        _copy_verified(src, dest)
    # A partial copy must never be left where it could look complete.
    assert not dest.exists()
    assert list(dest.parent.glob("*.part")) == []


def test_copy_verified_cleans_up_when_the_write_fails(tmp_path, monkeypatch):
    src = tmp_path / "src.bin"
    src.write_bytes(b"x" * 100)
    dest = tmp_path / "out" / "src.bin"

    def _fail(fd):
        raise OSError("No space left on device")

    monkeypatch.setattr(module.os, "fsync", _fail)
    with pytest.raises(OSError, match="No space left"):
        _copy_verified(src, dest)
    assert not dest.exists()
    assert list(dest.parent.glob("*.part")) == []


def _processing_session() -> module.ProcessingSession:
    return module.ProcessingSession(
        session_id="t",
        dive_id="dive_0001",
        dive_file="x",
        steps=[module.ProcessingStep(key=k, label=v) for k, v in module._STEP_LABELS],
    )


def test_verify_usb_accepts_a_source_file_that_was_always_empty(tmp_path):
    """An empty extension log is not a failed copy, and must not sink the run."""
    service = DiveProcessingService()
    usb = tmp_path / "usb"
    usb.mkdir()
    empty = usb / "extension.log"
    empty.touch()

    ctx = {"usb_dir": usb, "copied": [(empty, 0)]}
    detail = asyncio.run(service._step_verify_usb(_processing_session(), ctx))

    assert "1 file(s)" in detail


def test_verify_usb_rejects_a_truncated_copy(tmp_path):
    service = DiveProcessingService()
    usb = tmp_path / "usb"
    usb.mkdir()
    short = usb / "telemetry.mcap"
    short.write_bytes(b"x" * 10)

    ctx = {"usb_dir": usb, "copied": [(short, 4096)]}
    with pytest.raises(OSError, match="truncated"):
        asyncio.run(service._step_verify_usb(_processing_session(), ctx))


def test_verify_usb_rejects_a_file_that_never_landed(tmp_path):
    service = DiveProcessingService()
    usb = tmp_path / "usb"
    usb.mkdir()

    ctx = {"usb_dir": usb, "copied": [(usb / "gone.bin", 12)]}
    with pytest.raises(OSError, match="missing"):
        asyncio.run(service._step_verify_usb(_processing_session(), ctx))


# ── dive folder resolution ────────────────────────────────────────────────


def _make_ipcam_root(tmp_path, monkeypatch):
    """Point the resolver at an isolated internal recordings tree."""
    sub = module.settings.ipcam_recordings_subdir.strip("/").strip()
    data_root = tmp_path / "data"
    (data_root / sub).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(module, "_data_root", lambda: data_root)
    return data_root / sub


def test_resolve_dive_dir_prefers_usb_where_the_recorder_wrote(tmp_path, monkeypatch):
    """A dive recorded to a mounted stick must resolve on the stick, not internal.

    This is the regression: preflight used to look only internally, so a USB
    dive reported "no dive recording folder" and skipped the log/media steps.
    """
    _make_ipcam_root(tmp_path, monkeypatch)
    sub = module.settings.ipcam_recordings_subdir.strip("/").strip()
    usb_base = tmp_path / "usb" / sub
    usb_dive = usb_base / "dive_20260817_231959"
    usb_dive.mkdir(parents=True)
    (usb_dive / "on_bottom.ts").write_bytes(b"segment")

    monkeypatch.setattr(
        module.usb_storage, "get_recording_dir_if_available", lambda _sub: str(usb_base)
    )

    assert _resolve_dive_dir("20260817_231959") == usb_dive


def test_resolve_dive_dir_falls_back_to_internal_without_usb(tmp_path, monkeypatch):
    ipcam_root = _make_ipcam_root(tmp_path, monkeypatch)
    internal_dive = ipcam_root / "dive_20260817_231959"
    internal_dive.mkdir(parents=True)
    (internal_dive / "on_bottom.ts").write_bytes(b"segment")

    monkeypatch.setattr(
        module.usb_storage, "get_recording_dir_if_available", lambda _sub: None
    )

    assert _resolve_dive_dir("20260817_231959") == internal_dive


def test_resolve_dive_dir_prefers_the_root_that_holds_content(tmp_path, monkeypatch):
    """A bare USB dir (stick swapped) must not shadow segments left internally."""
    ipcam_root = _make_ipcam_root(tmp_path, monkeypatch)
    internal_dive = ipcam_root / "dive_20260817_231959"
    internal_dive.mkdir(parents=True)
    (internal_dive / "on_bottom.ts").write_bytes(b"segment")

    sub = module.settings.ipcam_recordings_subdir.strip("/").strip()
    usb_base = tmp_path / "usb" / sub
    (usb_base / "dive_20260817_231959").mkdir(parents=True)  # empty

    monkeypatch.setattr(
        module.usb_storage, "get_recording_dir_if_available", lambda _sub: str(usb_base)
    )

    assert _resolve_dive_dir("20260817_231959") == internal_dive


def test_resolve_dive_dir_none_when_missing_everywhere(tmp_path, monkeypatch):
    _make_ipcam_root(tmp_path, monkeypatch)
    monkeypatch.setattr(
        module.usb_storage, "get_recording_dir_if_available", lambda _sub: None
    )

    assert _resolve_dive_dir("20260817_231959") is None
    assert _resolve_dive_dir(None) is None


# ── RadCam Spy log selection ──────────────────────────────────────────────


def test_radcam_stamp_parsing():
    assert _radcam_stamp_from_name("radcam_20260727_101500.ndjson") == datetime(
        2026, 7, 27, 10, 15, 0, tzinfo=timezone.utc
    )
    assert _radcam_stamp_from_name("no-timestamp.ndjson") is None
    # A digit run somewhere else in the name is not a session start.
    assert _radcam_stamp_from_name("export_of_20260727_101500_notes.ndjson") is None


def test_radcam_collection_skips_empty_session_logs(tmp_path, monkeypatch):
    """An opened-but-unwritten session carries nothing worth copying."""
    logs_dir = tmp_path / "radcam" / "logs"
    logs_dir.mkdir(parents=True)
    written = logs_dir / "radcam_20260727_100500.ndjson"
    written.write_text('{"t":1}\n')
    empty = logs_dir / "radcam_20260727_101500.ndjson"
    empty.touch()
    for f in (written, empty):
        _set_mtime(f, datetime(2026, 7, 27, 10, 30, tzinfo=timezone.utc))

    monkeypatch.setattr(module.settings, "radcam_spy_logs_dir", str(logs_dir))
    service = DiveProcessingService()
    start = datetime(2026, 7, 27, 10, 0, tzinfo=timezone.utc)
    dest = tmp_path / "out"

    names = asyncio.run(
        service._collect_radcam_from_mount(start, start + timedelta(hours=1), dest)
    )

    assert names == [written.name]
    assert not (dest / empty.name).exists()


def test_radcam_collection_picks_only_overlapping_sessions(tmp_path, monkeypatch):
    logs_dir = tmp_path / "radcam" / "logs"
    logs_dir.mkdir(parents=True)
    during = logs_dir / "radcam_20260727_100500.ndjson"
    before = logs_dir / "radcam_20260720_080000.ndjson"
    for f in (during, before):
        f.write_text('{"t":1}\n')
    # A session spans its filename stamp to its last write, so the mtime is
    # what decides overlap for a session that started before the dive.
    _set_mtime(during, datetime(2026, 7, 27, 10, 30, tzinfo=timezone.utc))
    _set_mtime(before, datetime(2026, 7, 20, 8, 30, tzinfo=timezone.utc))

    monkeypatch.setattr(module.settings, "radcam_spy_logs_dir", str(logs_dir))
    service = DiveProcessingService()
    start = datetime(2026, 7, 27, 10, 0, tzinfo=timezone.utc)
    end = start + timedelta(hours=1)
    dest = tmp_path / "out"

    names = asyncio.run(service._collect_radcam_from_mount(start, end, dest))

    assert names == [during.name]
    assert (dest / during.name).exists()
    assert not (dest / before.name).exists()


def test_radcam_collection_returns_none_without_the_mount(tmp_path, monkeypatch):
    """Signals the caller to fall back to the extension's HTTP API."""
    monkeypatch.setattr(
        module.settings, "radcam_spy_logs_dir", str(tmp_path / "absent")
    )
    service = DiveProcessingService()
    start = datetime(2026, 7, 27, 10, 0, tzinfo=timezone.utc)
    result = asyncio.run(
        service._collect_radcam_from_mount(start, start, tmp_path / "out")
    )
    assert result is None


def test_radcam_http_collection_downloads_overlapping_sessions(tmp_path, monkeypatch):
    """Matches the RadCam Spy routes, where a bare /api/logs/<name> is DELETE only."""
    import httpx

    during = "radcam_20260727_100500.ndjson"
    before = "radcam_20260720_080000.ndjson"
    listing = {
        "logs": [
            {"name": during, "modified": "2026-07-27T10:30:00.123456"},
            {"name": before, "modified": "2026-07-20T08:30:00.000000"},
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/logs":
            return httpx.Response(200, json=listing)
        if request.method == "GET" and request.url.path == f"/api/logs/{during}/download":
            return httpx.Response(200, content=b'{"t":1}\n')
        return httpx.Response(405)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        module.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    service = DiveProcessingService()
    start = datetime(2026, 7, 27, 10, 0, tzinfo=timezone.utc)
    dest = tmp_path / "out"

    names = asyncio.run(
        service._collect_radcam_over_http(start, start + timedelta(hours=1), dest)
    )

    assert names == [during]
    assert (dest / during).read_bytes() == b'{"t":1}\n'
    assert not (dest / before).exists()


class _FakeRecorder:
    """Stand-in for services.ip_camera_recorder during quiesce."""

    SNAPSHOT_SUBDIR = "photos"

    def __init__(self, recording: bool) -> None:
        self._recording = recording
        self.stopped = False

    def is_recording(self) -> bool:
        return self._recording

    async def stop_recording(self) -> None:
        self._recording = False
        self.stopped = True

    def last_base_stamp(self) -> str | None:
        return None

    def clear_snapshot_state(self) -> None:
        return None


def test_release_working_dir_only_after_copies_match(tmp_path: Path) -> None:
    doris = tmp_path / "DORIS"
    usb_dir = doris / "dives" / "reef"
    work = doris / "userdata" / "ipcam_recordings" / "dive_20260101_000000"
    (usb_dir / "video").mkdir(parents=True)
    (work / "logs").mkdir(parents=True)
    (work / "clip.mp4").write_bytes(b"video")
    (usb_dir / "video" / "clip.mp4").write_bytes(b"video")
    (work / "logs" / "doris.log").write_bytes(b"log")
    system = doris / "system" / "logs" / "reef"
    system.mkdir(parents=True)
    (system / "doris.log").write_bytes(b"log")

    released = _release_copied_working_dir(
        {"dive_dir": work, "usb_dir": usb_dir, "slug": "reef"}
    )

    assert released == work.name
    assert not work.exists()


def test_release_accepts_a_stale_finalize_log_snapshot(tmp_path: Path) -> None:
    """Finalize's doris.log snapshot is older and smaller than the system copy."""
    doris = tmp_path / "DORIS"
    usb_dir = doris / "dives" / "reef"
    work = doris / "userdata" / "ipcam_recordings" / "dive_20260101_000000"
    (work / "logs").mkdir(parents=True)
    usb_dir.mkdir(parents=True)
    (work / "logs" / "doris.log").write_bytes(b"log")
    system = doris / "system" / "logs" / "reef"
    system.mkdir(parents=True)
    (system / "doris.log").write_bytes(b"log plus later lines")

    released = _release_copied_working_dir(
        {"dive_dir": work, "usb_dir": usb_dir, "slug": "reef"}
    )

    assert released == work.name


def test_release_ignores_files_a_desktop_os_left_behind(tmp_path: Path) -> None:
    doris = tmp_path / "DORIS"
    usb_dir = doris / "dives" / "reef"
    work = doris / "userdata" / "ipcam_recordings" / "dive_20260101_000000"
    work.mkdir(parents=True)
    usb_dir.mkdir(parents=True)
    (work / "._clip.mp4").write_bytes(b"mac metadata")
    (work / ".DS_Store").write_bytes(b"finder")

    released = _release_copied_working_dir(
        {"dive_dir": work, "usb_dir": usb_dir, "slug": "reef"}
    )

    assert released == work.name


def test_media_leaves_macos_sidecars_out_of_the_video_folder(tmp_path: Path) -> None:
    doris = tmp_path / "DORIS"
    usb_dir = doris / "dives" / "reef"
    work = doris / "userdata" / "ipcam_recordings" / "dive_20260101_000000"
    work.mkdir(parents=True)
    (work / "clip.mp4").write_bytes(b"video")
    (work / "._clip.mp4").write_bytes(b"mac metadata")
    ctx = {"dive_dir": work, "usb_dir": usb_dir, "copied": []}

    detail = asyncio.run(DiveProcessingService()._step_media(_media_session(), ctx))

    assert detail == "1 video(s), 0 photo(s)"
    assert not (usb_dir / "video" / "._clip.mp4").exists()


def _media_session() -> "module.ProcessingSession":
    return module.ProcessingSession(
        session_id="t", dive_id="dive_0001", dive_file="",
        steps=[module.ProcessingStep(key=k, label=v) for k, v in module._STEP_LABELS],
    )


def test_media_moves_videos_into_the_dive_folder_on_the_same_stick(
    tmp_path: Path,
) -> None:
    doris = tmp_path / "DORIS"
    usb_dir = doris / "dives" / "reef"
    work = doris / "userdata" / "ipcam_recordings" / "dive_20260101_000000"
    (work / "photos").mkdir(parents=True)
    (work / "clip.mp4").write_bytes(b"video")
    (work / "photos" / "shot.jpg").write_bytes(b"jpg")
    (work / "stream_log.jsonl").write_text("{}\n")
    ctx = {"dive_dir": work, "usb_dir": usb_dir, "copied": []}

    detail = asyncio.run(DiveProcessingService()._step_media(_media_session(), ctx))

    assert detail == "1 video(s), 1 photo(s)"
    assert (usb_dir / "video" / "clip.mp4").read_bytes() == b"video"
    assert (usb_dir / "photos" / "shot.jpg").is_file()
    assert (usb_dir / "camera" / "stream_log.jsonl").is_file()
    assert not (work / "clip.mp4").exists()
    assert (usb_dir / "video" / "clip.mp4", 5) in ctx["copied"]


def test_media_copies_internal_recordings_to_another_filesystem(
    tmp_path: Path, monkeypatch
) -> None:
    usb_dir = tmp_path / "usb" / "DORIS" / "dives" / "reef"
    internal = tmp_path / "internal" / "dive_20260101_000000"
    internal.mkdir(parents=True)
    (internal / "clip.mp4").write_bytes(b"video")
    monkeypatch.setattr(module, "_same_filesystem", lambda a, b: False)
    ctx = {"dive_dir": internal, "usb_dir": usb_dir, "copied": []}

    asyncio.run(DiveProcessingService()._step_media(_media_session(), ctx))

    assert (usb_dir / "video" / "clip.mp4").is_file()
    assert (internal / "clip.mp4").is_file()


def test_release_leaves_internal_recordings(tmp_path: Path) -> None:
    usb_dir = tmp_path / "DORIS" / "dives" / "reef"
    usb_dir.mkdir(parents=True)
    internal = tmp_path / "internal" / "dive_x"
    internal.mkdir(parents=True)
    (internal / "clip.mp4").write_bytes(b"video")
    (usb_dir / "clip.mp4").write_bytes(b"video")

    assert (
        _release_copied_working_dir(
            {"dive_dir": internal, "usb_dir": usb_dir, "slug": "reef"}
        )
        is None
    )
    assert (internal / "clip.mp4").is_file()
