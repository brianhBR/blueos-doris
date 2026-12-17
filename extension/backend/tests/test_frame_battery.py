"""Battery capacity is an operator choice, never a frame blocker."""

from doris.services.frame import BATTERY_CAPACITY_VALUES, FrameService


def _vehicle_params(capacity: float) -> dict[str, float]:
    frame = FrameService().load_frame_definition()
    params = {
        name: float(value)
        for name, value in frame["parameters"].items()
        if name in FrameService()._get_critical_param_names()
    }
    params["BATT_CAPACITY"] = capacity
    return params


def _service_with(monkeypatch, capacity: float) -> FrameService:
    service = FrameService()

    async def fake_fetch():
        return _vehicle_params(capacity)

    monkeypatch.setattr(service, "fetch_key_params", fake_fetch)
    return service


def test_frame_default_is_a_known_pack():
    frame = FrameService().load_frame_definition()
    assert frame["parameters"]["BATT_CAPACITY"] == 20000
    assert 20000 in BATTERY_CAPACITY_VALUES
    assert "BATT_CAPACITY" not in frame["critical_params"]


async def test_known_pack_other_than_default_is_clean(monkeypatch):
    status = await _service_with(monkeypatch, 18000).get_frame_status()
    assert status["frame_applied"] is True
    assert status["battery"]["capacity_known"] is True
    assert status["warnings"] == []


async def test_unknown_capacity_warns_without_blocking(monkeypatch):
    status = await _service_with(monkeypatch, 12345).get_frame_status()
    assert status["frame_applied"] is True
    assert "BATT_CAPACITY" not in status["critical_mismatches"]
    assert any("12345 mAh" in w for w in status["warnings"])


async def test_set_rejects_unknown_capacity():
    result = await FrameService().set_battery_capacity(12345)
    assert result["success"] is False
