"""Tests for the AGT safe-surface MAVLink protocol."""

import asyncio
import json

from doris.services import safe_surface as module
from doris.services.safe_surface import (
    SafeSurfaceService,
    _decode_name,
    _disarm_payload,
    _heartbeat_armed,
    _named_float_payload,
    parse_named_value,
)


def _raw_message(component: int, raw_name: list[str], value: float) -> str:
    """A named float whose ten-byte name field is passed through verbatim."""
    return json.dumps({
        "header": {"system_id": 1, "component_id": component},
        "message": {
            "type": "NAMED_VALUE_FLOAT",
            "name": raw_name,
            "value": value,
        },
    })


def _message(component: int, name: str, value: float, system: int = 1) -> str:
    return json.dumps({
        "header": {"system_id": system, "component_id": component},
        "message": {
            "type": "NAMED_VALUE_FLOAT",
            "name": list(name.ljust(10, "\x00")),
            "value": value,
        },
    })


COMPATIBLE_FIRMWARE = {
    "known": True,
    "compatible": True,
    "version": "v0.3.0",
    "min_required": "v0.3.0",
}
OLD_FIRMWARE = {
    "known": True,
    "compatible": False,
    "version": "v0.2.3",
    "min_required": "v0.3.0",
}


def _healthy_frame() -> dict:
    return {"frame_applied": True, "relay": {"ok": True}}


def _healthy_agt_service() -> SafeSurfaceService:
    service = SafeSurfaceService()
    service.process_named_value(
        1,
        192,
        "AGT_CAP",
        float(module.CAP_AGT_RELEASE_OWNER | module.CAP_SAFE_SHUTDOWN),
    )
    service.process_named_value(1, 192, "REL_STAT", 0.0)
    service.process_named_value(1, 1, "RELAY", 0.0)
    return service


def test_parse_named_value():
    assert parse_named_value(_message(192, "AGT_CAP", 3)) == (
        1, 192, "AGT_CAP", 3.0,
    )
    assert parse_named_value(json.dumps({"message": {"type": "STATUSTEXT"}})) is None


def test_decode_name_truncates_at_the_terminator():
    """Padding past the terminator is the sender's business, not part of the name.

    These are the exact ten-byte fields the AGT was measured transmitting: the
    packer copied all ten bytes out of a shorter string literal, so fragments of
    whatever the linker put next in .rodata trailed the terminator. Deleting
    every NUL instead of stopping at the first one produced 'AGT_CAPRE' and
    'PWR_SHDNv', which match no name we handle.
    """
    assert _decode_name(list("AGT_CAP\x00RE")) == "AGT_CAP"
    assert _decode_name(list("PWR_SHDN\x00v")) == "PWR_SHDN"
    assert _decode_name(list("REL_STAT\x00P")) == "REL_STAT"
    assert _decode_name(list("AGT_CAP\x00\x00\x00")) == "AGT_CAP"
    assert _decode_name(list("ABCDEFGHIJ")) == "ABCDEFGHIJ"
    assert _decode_name("AGT_CAP\x00RE") == "AGT_CAP"
    assert _decode_name(None) == ""


def test_agt_protocol_survives_uncleared_name_padding():
    """The messages must land even from a sender that leaves its padding dirty.

    This is the whole failure: with the names unrecognised the service saw no
    capability advertisement and no release status, so it reported the AGT
    release path unavailable while the AGT was in fact announcing it once a
    second.
    """
    service = SafeSurfaceService()
    for raw, value in (
        (list("AGT_CAP\x00RE"), float(module.REQUIRED_CAPABILITIES)),
        (list("REL_STAT\x00P"), 0.0),
    ):
        parsed = parse_named_value(_raw_message(192, raw, value))
        assert parsed is not None
        service.process_named_value(*parsed)

    assert service.state.capabilities == module.REQUIRED_CAPABILITIES
    assert service.state.release_actual is False


def test_parse_named_value_rejects_nonfinite_and_malformed_values():
    assert parse_named_value(_message(192, "AGT_CAP", float("nan"))) is None
    assert parse_named_value(_message(192, "AGT_CAP", float("inf"))) is None
    assert parse_named_value(_message(192, "AGT_CAP", float("-inf"))) is None
    malformed = json.loads(_message(192, "AGT_CAP", 3.0))
    malformed["message"]["value"] = "not-a-number"
    assert parse_named_value(json.dumps(malformed)) is None


def test_process_rejects_invalid_capability_values():
    service = SafeSurfaceService()
    for value in (float("nan"), float("inf"), -1.0, 3.5, 256.0, "bad"):
        service.process_named_value(1, 192, "AGT_CAP", value)
        assert service.state.capabilities is None
        assert service.state.last_capability_update_monotonic is None


def test_process_rejects_out_of_range_binary_values():
    service = SafeSurfaceService()
    for name, component in (("RELAY", 1), ("REL_STAT", 192), ("PWR_SHDN", 192)):
        for value in (float("nan"), float("inf"), -0.11, 0.11, 0.5, 0.89, 1.11):
            service.process_named_value(1, component, name, value)
        if name == "RELAY":
            assert service.state.release_requested is None
        elif name == "REL_STAT":
            assert service.state.release_actual is None
        else:
            assert service.state.power_shutdown_requested is False


def test_process_accepts_agt_binary_tolerance_boundaries():
    service = SafeSurfaceService()
    service.process_named_value(1, 1, "RELAY", -0.1)
    service.process_named_value(1, 192, "REL_STAT", 0.9)
    assert service.state.release_requested is False
    assert service.state.release_actual is True


def test_status_unknown_is_not_compatible():
    service = SafeSurfaceService()
    status = service.status({
        "known": False,
        "compatible": None,
    })
    assert status["capabilities_known"] is False
    assert status["capabilities_compatible"] is False
    assert status["compatible"] is False


def test_release_request_and_actual_mismatch():
    service = SafeSurfaceService()
    service.process_named_value(1, 1, "RELAY", 1.0)
    service.process_named_value(1, 192, "REL_STAT", 0.0)
    assert service.status()["release_mismatch"] is True


def test_wrong_source_cannot_change_shutdown_state():
    service = SafeSurfaceService()
    service.process_named_value(1, 191, "PWR_SHDN", 1.0)
    service.process_named_value(255, 192, "PWR_SHDN", 1.0)
    assert service.state.shutdown_state in {"bench_disabled", "idle"}
    assert service.state.power_shutdown_requested is False
    assert service._shutdown_task is None


def test_power_stage_confirmation_requires_valid_agt_message():
    service = SafeSurfaceService()
    service.process_named_value(
        1, 191, "PWR_STAGE", module.POWER_STAGE_ACKNOWLEDGED
    )
    service.process_named_value(1, 192, "PWR_STAGE", 4.0)
    assert service.state.power_shutdown_stage is None
    assert service._power_acknowledged.is_set() is False

    service.process_named_value(
        1, 192, "PWR_STAGE", module.POWER_STAGE_ACKNOWLEDGED
    )
    assert (
        service.state.power_shutdown_stage
        == module.POWER_STAGE_ACKNOWLEDGED
    )
    assert service._power_acknowledged.is_set() is True


def test_capability_and_firmware_are_both_required():
    service = SafeSurfaceService()
    service.process_named_value(1, 192, "AGT_CAP", 3.0)
    assert service.status({"compatible": False})["compatible"] is False
    assert service.status({"compatible": True})["compatible"] is True


def test_ack_payload_uses_agt_accepted_source():
    payload = _named_float_payload("PWR_ACK", 1.0)
    assert payload["header"]["system_id"] == 1
    assert payload["header"]["component_id"] == 191
    assert payload["message"]["value"] == 1.0


def test_disarm_payload_targets_the_autopilot():
    payload = _disarm_payload()
    message = payload["message"]

    assert message["command"]["type"] == "MAV_CMD_COMPONENT_ARM_DISARM"
    assert message["target_system"] == 1
    assert message["target_component"] == 1
    assert message["param1"] == 0.0


def test_heartbeat_armed_decodes_mavlink2rest_base_mode():
    assert _heartbeat_armed({
        "type": "HEARTBEAT",
        "base_mode": {"bits": module.MAV_MODE_FLAG_SAFETY_ARMED},
    }) is True
    assert _heartbeat_armed({
        "type": "HEARTBEAT",
        "base_mode": {"bits": 0},
    }) is False
    assert _heartbeat_armed({"type": "STATUSTEXT"}) is None


async def test_shutdown_does_not_depend_on_runtime_firmware_check(monkeypatch):
    monkeypatch.setattr(module, "automatic_payload_shutdown_enabled", lambda: True)
    service = SafeSurfaceService()
    started = asyncio.Event()

    async def sequence():
        started.set()

    monkeypatch.setattr(service, "_shutdown_sequence", sequence)
    service.process_named_value(1, 192, "AGT_CAP", 3.0)
    service.process_named_value(1, 192, "PWR_SHDN", 1.0)
    await started.wait()
    assert service._shutdown_task is not None
    assert service.state.shutdown_error is None


def test_shutdown_requires_fresh_capability(monkeypatch):
    monkeypatch.setattr(module, "automatic_payload_shutdown_enabled", lambda: True)
    monkeypatch.setattr(module.time, "monotonic", lambda: 100.0)
    service = SafeSurfaceService()
    service.process_named_value(1, 192, "AGT_CAP", 3.0)

    monkeypatch.setattr(module.time, "monotonic", lambda: 106.0)
    service.process_named_value(1, 192, "PWR_SHDN", 1.0)

    assert service._shutdown_task is None
    assert service.state.shutdown_error == "AGT capability advertisement is stale"


async def test_repeated_shutdown_request_spawns_one_task(monkeypatch):
    monkeypatch.setattr(module, "automatic_payload_shutdown_enabled", lambda: True)
    service = SafeSurfaceService()
    service.process_named_value(1, 192, "AGT_CAP", 3.0)
    started = []
    release = asyncio.Event()

    async def sequence():
        started.append(True)
        await release.wait()

    monkeypatch.setattr(service, "_shutdown_sequence", sequence)
    service.process_named_value(1, 192, "PWR_SHDN", 1.0)
    service.process_named_value(1, 192, "PWR_SHDN", 1.0)
    await asyncio.sleep(0)
    assert len(started) == 1

    release.set()
    await service._shutdown_task
    service.process_named_value(1, 192, "PWR_SHDN", 0.0)
    assert service._shutdown_request_latched is False
    assert service.state.power_shutdown_requested is False
    assert service.state.shutdown_state == "idle"


async def test_bench_mode_quiesces_without_ack_or_poweroff(monkeypatch):
    monkeypatch.setattr(module, "automatic_payload_shutdown_enabled", lambda: False)
    service = SafeSurfaceService()
    events = []

    async def disarm_and_finalize():
        events.extend(["disarm", "flush"])

    async def forbidden(*args, **kwargs):
        raise AssertionError("bench mode must not ACK or power off")

    monkeypatch.setattr(service, "_disarm_and_finalize", disarm_and_finalize)
    monkeypatch.setattr(service, "_send_named_float", forbidden)
    monkeypatch.setattr(service, "_run_host_command", forbidden)

    service.process_named_value(1, 192, "PWR_SHDN", 1.0)
    assert service._shutdown_task is not None
    await service._shutdown_task

    assert events == ["disarm", "flush"]
    assert service.state.shutdown_state == "bench_disabled"
    assert service.state.power_shutdown_requested is True


async def test_failed_shutdown_allows_retry(monkeypatch):
    monkeypatch.setattr(module, "automatic_payload_shutdown_enabled", lambda: True)
    service = SafeSurfaceService()
    service._shutdown_request_latched = True

    async def fail_disarm_and_finalize():
        raise RuntimeError("flush failed")

    monkeypatch.setattr(
        service, "_disarm_and_finalize", fail_disarm_and_finalize
    )
    await service._shutdown_sequence()
    assert service.state.shutdown_state == "error"
    assert service._shutdown_request_latched is False

    retries = []

    async def retry():
        retries.append(True)

    monkeypatch.setattr(service, "_shutdown_sequence", retry)
    service.process_named_value(
        1, 192, "AGT_CAP", float(module.REQUIRED_CAPABILITIES)
    )
    service.process_named_value(1, 192, "PWR_SHDN", 1.0)
    await service._shutdown_task
    assert retries == [True]


def test_agt_status_staleness(monkeypatch):
    service = SafeSurfaceService()
    monkeypatch.setattr(module.time, "monotonic", lambda: 100.0)
    service.process_named_value(1, 192, "AGT_CAP", 3.0)
    service.process_named_value(1, 192, "REL_STAT", 0.0)
    monkeypatch.setattr(module.time, "monotonic", lambda: 104.9)
    assert service.status()["agt_status_stale"] is False
    monkeypatch.setattr(module.time, "monotonic", lambda: 105.1)
    assert service.status()["agt_status_stale"] is True


def test_release_request_freshness_is_independent(monkeypatch):
    service = SafeSurfaceService()
    monkeypatch.setattr(module.time, "monotonic", lambda: 100.0)
    service.process_named_value(1, 1, "RELAY", 0.0)
    service.process_named_value(1, 192, "AGT_CAP", 3.0)
    service.process_named_value(1, 192, "REL_STAT", 0.0)

    monkeypatch.setattr(module.time, "monotonic", lambda: 106.0)
    service.process_named_value(1, 192, "AGT_CAP", 3.0)
    service.process_named_value(1, 192, "REL_STAT", 0.0)
    status = service.status()
    assert status["agt_status_stale"] is False
    assert status["release_request_stale"] is True
    assert status["release_request_known"] is False


def test_navigator_only_config_can_start_mission():
    service = SafeSurfaceService()
    readiness = service.evaluate_release_readiness(OLD_FIRMWARE, _healthy_frame())
    assert readiness["ready"] is True
    assert readiness["blockers"] == []
    assert readiness["navigator_release_available"] is True
    assert readiness["agt_release_available"] is False
    assert readiness["warnings"]


def test_agt_only_config_can_start_mission():
    service = _healthy_agt_service()
    frame = {"frame_applied": True, "relay": {"ok": False}}
    readiness = service.evaluate_release_readiness(COMPATIBLE_FIRMWARE, frame)
    assert readiness["ready"] is True
    assert readiness["agt_release_available"] is True
    assert readiness["navigator_release_available"] is False
    assert any("Navigator release output" in w for w in readiness["warnings"])


def test_blocker_names_the_mismatched_frame_parameter():
    service = SafeSurfaceService()
    frame = {
        "frame_applied": False,
        "relay": {"ok": True},
        "critical_mismatches": {"SCR_ENABLE": {"expected": 1, "actual": 0.0}},
    }
    readiness = service.evaluate_release_readiness(OLD_FIRMWARE, frame)
    assert readiness["ready"] is False
    assert any("SCR_ENABLE is 0.0" in b for b in readiness["blockers"])
    assert not any("RELAY1_FUNCTION" in b for b in readiness["blockers"])


def test_losing_both_release_paths_blocks_mission():
    service = SafeSurfaceService()
    frame = {"frame_applied": False, "relay": {"ok": False}}
    readiness = service.evaluate_release_readiness(OLD_FIRMWARE, frame)
    assert readiness["ready"] is False
    assert (
        "Neither the Navigator nor the AGT release path is available"
        in readiness["blockers"]
    )


def test_release_mismatch_only_removes_the_agt_path():
    service = _healthy_agt_service()
    service.process_named_value(1, 1, "RELAY", 1.0)
    readiness = service.evaluate_release_readiness(
        COMPATIBLE_FIRMWARE, _healthy_frame()
    )
    assert readiness["agt_release_available"] is False
    assert readiness["ready"] is True
    assert any("disagree" in w for w in readiness["warnings"])


def test_enabled_shutdown_does_not_require_the_agt_release_path(monkeypatch):
    monkeypatch.setattr(module, "automatic_payload_shutdown_enabled", lambda: True)
    degraded = SafeSurfaceService().evaluate_release_readiness(
        OLD_FIRMWARE, _healthy_frame()
    )
    assert degraded["ready"] is True
    assert degraded["blockers"] == []
    assert degraded["navigator_release_available"] is True
    assert degraded["agt_release_available"] is False


async def test_ack_precedes_poweroff(monkeypatch):
    service = SafeSurfaceService()
    events = []

    async def disarm_and_finalize():
        events.extend(["disarm", "flush"])

    async def command(command):
        events.append(command)
        return True

    async def send_ack(name, value):
        events.append(f"{name}={value:g}")
        service.process_named_value(
            1, 192, "PWR_STAGE", module.POWER_STAGE_ACKNOWLEDGED
        )
        return True

    monkeypatch.setattr(service, "_disarm_and_finalize", disarm_and_finalize)
    monkeypatch.setattr(service, "_run_host_command", command)
    monkeypatch.setattr(service, "_send_named_float", send_ack)

    await service._shutdown_sequence()

    assert events == [
        "disarm",
        "flush",
        "sync",
        "PWR_ACK=1",
        "sudo systemctl poweroff",
    ]

async def test_ack_repeats_until_agt_confirms(monkeypatch):
    service = SafeSurfaceService()
    attempts = 0

    async def send_ack(name, value):
        nonlocal attempts
        assert (name, value) == ("PWR_ACK", 1.0)
        attempts += 1
        if attempts == 3:
            service.process_named_value(
                1, 192, "PWR_STAGE", module.POWER_STAGE_ACKNOWLEDGED
            )
        return True

    monkeypatch.setattr(module, "POWER_ACK_RETRY_INTERVAL_S", 0.001)
    monkeypatch.setattr(service, "_send_named_float", send_ack)

    assert await service._confirm_power_acknowledgement() is True
    assert attempts == 3


async def test_unconfirmed_ack_withholds_poweroff(monkeypatch):
    service = SafeSurfaceService()
    commands = []

    async def disarm_and_finalize():
        return None

    async def command(command):
        commands.append(command)
        return True

    async def send_ack(name, value):
        return True

    monkeypatch.setattr(module, "POWER_ACK_CONFIRM_TIMEOUT_S", 0.003)
    monkeypatch.setattr(module, "POWER_ACK_RETRY_INTERVAL_S", 0.001)
    monkeypatch.setattr(service, "_disarm_and_finalize", disarm_and_finalize)
    monkeypatch.setattr(service, "_run_host_command", command)
    monkeypatch.setattr(service, "_send_named_float", send_ack)

    await service._shutdown_sequence()

    assert commands == ["sync"]
    assert service.state.shutdown_state == "error"
    assert service.state.shutdown_error == (
        "AGT did not confirm shutdown acknowledgement"
    )


async def test_unconfirmed_disarm_withholds_ack_and_poweroff(monkeypatch):
    service = SafeSurfaceService()
    events = []

    async def disarm():
        events.append("disarm")
        return False

    async def forbidden(*args, **kwargs):
        raise AssertionError("failed disarm must stop the shutdown sequence")

    monkeypatch.setattr(service, "_disarm_autopilot", disarm)
    monkeypatch.setattr(service, "_flush_and_finalize", forbidden)
    monkeypatch.setattr(service, "_send_named_float", forbidden)
    monkeypatch.setattr(service, "_run_host_command", forbidden)

    await service._shutdown_sequence()

    assert events == ["disarm"]
    assert service.state.shutdown_state == "error"
    assert service.state.shutdown_error == "autopilot disarm was not confirmed"


def test_recovery_is_latched_from_the_lua_state():
    """A late UI poll needs proof the dive finished, not just that it stopped."""
    service = SafeSurfaceService()
    assert service.recovery_seen() is False

    service.process_named_value(1, 1, "STATE", 3.0)  # ASCENT
    assert service.recovery_seen() is False

    service.process_named_value(1, 1, "STATE", 4.0)  # RECOVERY
    assert service.recovery_seen() is True

    # Lua restarting in CONFIG after a deck power cycle must not clear it.
    service.process_named_value(1, 1, "STATE", -1.0)
    assert service.recovery_seen() is True


def test_recovery_latch_ignores_other_senders():
    service = SafeSurfaceService()
    service.process_named_value(1, 192, "STATE", 4.0)
    service.process_named_value(2, 1, "STATE", 4.0)
    assert service.recovery_seen() is False


async def test_shutdown_defers_heavy_processing(monkeypatch, tmp_path):
    """The AGT holds power up while it waits, so this path must stay cheap."""
    monkeypatch.setattr(module, "automatic_payload_shutdown_enabled", lambda: True)
    service = SafeSurfaceService()
    service._shutdown_request_latched = True

    from doris.services import dive_processing

    monkeypatch.setattr(dive_processing, "_data_root", lambda: tmp_path)

    def _explode(*args, **kwargs):
        raise AssertionError("shutdown must not run post-processing")

    monkeypatch.setattr(dive_processing.binlog, "archive_dive_bin_logs", _explode)
    monkeypatch.setattr(
        dive_processing.dive_csv_export, "export_dive_csv_to_usb", _explode
    )

    events: list[str] = []

    async def command(command):
        events.append(command)
        return True

    async def send_ack(name, value):
        events.append(f"{name}={value:g}")
        service.process_named_value(
            1, 192, "PWR_STAGE", module.POWER_STAGE_ACKNOWLEDGED
        )
        return True

    async def disarm():
        events.append("disarm")
        return True

    monkeypatch.setattr(service, "_disarm_autopilot", disarm)
    monkeypatch.setattr(service, "_run_host_command", command)
    monkeypatch.setattr(service, "_send_named_float", send_ack)

    await service._shutdown_sequence()

    assert events == [
        "disarm",
        "sync",
        "PWR_ACK=1",
        "sudo systemctl poweroff",
    ]
