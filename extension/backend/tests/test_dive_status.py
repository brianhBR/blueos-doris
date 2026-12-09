"""Tests for reading dive status from the vehicle's DORIS_* parameters."""

from doris.services import dive as module
from doris.services.dive import DiveService


def _fake_reads(service: DiveService, values: dict[str, float | None]) -> None:
    async def fake_read(name: str) -> float | None:
        return values.get(name)

    service._read_param_float = fake_read  # type: ignore[assignment]


async def test_unreadable_params_after_boot_are_not_verified() -> None:
    """A fresh backend that cannot read the autopilot must not report an end.

    Its last known DORIS_START is 0, so ``active`` is False, but that is a
    guess: the dive may still be armed in EEPROM and waiting for the gate.
    """
    service = DiveService()
    _fake_reads(service, {})

    status = await service.get_status()

    assert status["active"] is False
    assert status["verified"] is False


async def test_pre_gate_dive_after_power_cycle_is_active() -> None:
    """Lua reboots into CONFIG with DORIS_START still set from the lab."""
    service = DiveService()
    _fake_reads(service, {module.PARAM_NAME: 1.0, module.STATE_PARAM: -1.0})

    status = await service.get_status()

    assert status["active"] is True
    assert status["verified"] is True
    assert status["doris_script_state_name"] == "CONFIG"


async def test_confirmed_idle_vehicle_is_verified_inactive() -> None:
    service = DiveService()
    _fake_reads(service, {module.PARAM_NAME: 0.0, module.STATE_PARAM: -1.0})

    status = await service.get_status()

    assert status["active"] is False
    assert status["verified"] is True


async def test_param_read_retries_past_other_streamed_params() -> None:
    """Just after boot the cached PARAM_VALUE is usually another parameter."""

    class _Response:
        def __init__(self, name: str, value: float) -> None:
            self._body = {"message": {"param_id": list(name), "param_value": value}}

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return self._body

    class _Client:
        is_closed = False

        def __init__(self) -> None:
            self.replies = [
                _Response("BATT_ARM_VOLT", 14.0),
                _Response("EK3_SRC1_POSXY", 1.0),
                _Response(module.PARAM_NAME, 1.0),
            ]

        async def get(self, _url: str) -> _Response:
            return self.replies.pop(0)

    service = DiveService()
    service._client = _Client()  # type: ignore[assignment]

    async def no_request(_name: str) -> None:
        pass

    service._request_param = no_request  # type: ignore[assignment]

    assert await service._read_param_float(module.PARAM_NAME) == 1.0
