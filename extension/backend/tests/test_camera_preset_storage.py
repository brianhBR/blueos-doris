"""Camera preset persistence + duplicate-name protection.

Presets are stored one JSON file per name under
``DATA_ROOT/userdata/camera_presets/<slug>.json``.  Because the filename is a
slug of the name, two *different* names that slugify to the same stem
(``"Reef"`` vs ``"reef"``) would collide on disk.  ``save_camera_preset`` must
reject that instead of silently overwriting, while still allowing a same-name
save to update the preset in place.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from doris.models.camera import CameraPreset
from doris.services.storage import PresetNameConflictError, StorageService


@pytest.fixture
def svc(tmp_path: Path) -> StorageService:
    root = tmp_path
    media_root = root / "userdata" / "recorder"
    ipcam_root = root / "userdata" / "ipcam_recordings"
    media_root.mkdir(parents=True, exist_ok=True)
    ipcam_root.mkdir(parents=True, exist_ok=True)
    return StorageService(root=root, media_root=media_root, ipcam_root=ipcam_root)


async def test_save_and_load_roundtrip(svc: StorageService) -> None:
    saved = await svc.save_camera_preset(CameraPreset(name="Reef Daylight"))
    assert saved.name == "Reef Daylight"
    loaded = await svc.load_camera_preset("Reef Daylight")
    assert loaded is not None
    assert loaded.name == "Reef Daylight"


async def test_same_name_updates_in_place(svc: StorageService) -> None:
    await svc.save_camera_preset(CameraPreset(name="Reef"))
    # Re-saving the same name must not raise and must not create a second file.
    await svc.save_camera_preset(CameraPreset(name="Reef", camera_model="radcam"))
    presets = await svc.list_camera_presets()
    assert [p.name for p in presets if p.name == "Reef"] == ["Reef"]


@pytest.mark.parametrize("collision", ["reef", "Reef!", "  reef  "])
async def test_slug_collision_rejected(svc: StorageService, collision: str) -> None:
    await svc.save_camera_preset(CameraPreset(name="Reef"))
    with pytest.raises(PresetNameConflictError):
        await svc.save_camera_preset(CameraPreset(name=collision))
    # The original preset must be left untouched by the rejected save.
    loaded = await svc.load_camera_preset("Reef")
    assert loaded is not None
    assert loaded.name == "Reef"


async def test_distinct_names_coexist(svc: StorageService) -> None:
    await svc.save_camera_preset(CameraPreset(name="Reef Day"))
    await svc.save_camera_preset(CameraPreset(name="Reef Night"))
    names = {p.name for p in await svc.list_camera_presets()}
    assert names == {"Reef Day", "Reef Night"}
