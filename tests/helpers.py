"""A set-up Neighborhood Watch with fake cameras and AI models, shared by the tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch
import pytest

from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_mock_service,
)
from homeassistant.components.camera import Image
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.setup import async_setup_component

from custom_components.neighborhood_watch.const import DOMAIN, EVENT_SIGHTING
from .test_ha_integration import FIRST, NIGHT, SECOND, FakeAI, animal_sub, camera_sub


def species_sub(name: str, **extra: Any) -> ConfigSubentryData:
    return ConfigSubentryData(
        data={
            "name": name,
            "slug": name.lower(),
            "description": "",
            "alert_scope": "never",
            "alert_cameras": [],
            "critical_switch": False,
            "pest": False,
            "in_summary": True,
            **extra,
        },
        subentry_type="species",
        title=name,
        unique_id=f"species_{name.lower()}",
    )


def person_sub(name: str, **extra: Any) -> ConfigSubentryData:
    return ConfigSubentryData(
        data={
            "name": name,
            "person": f"person.{name.lower()}",
            "notify_service": f"mobile_app_{name.lower()}",
            "quiet_zones": [],
            "missing_alerts": False,
            "critical_sound": "chime.wav",
            "critical_volume": 0.7,
            **extra,
        },
        subentry_type="recipient",
        title=name,
    )


@pytest.fixture
async def watch(hass: HomeAssistant, tmp_path: Path, freezer):
    freezer.move_to(NIGHT)
    hass.config.config_dir = str(tmp_path)
    hass.config.media_dirs = {"local": str(tmp_path / "media")}
    hass.config.external_url = "https://example.ui.nabu.casa"
    assert await async_setup_component(hass, "homeassistant", {})
    for model in (FIRST, SECOND):
        hass.states.async_set(model, "unknown")
    for slug in ("garage", "yard"):
        hass.states.async_set(f"binary_sensor.{slug}_motion", "off")
        hass.states.async_set(f"binary_sensor.{slug}_person", "off")
    hass.states.async_set("light.garage_flood", "off")
    hass.states.async_set("light.porch", "on")
    hass.states.async_set("person.ann", "Work")
    hass.states.async_set("person.bo", "home")
    hass.states.async_set("zone.work", "0", {"friendly_name": "Work"})

    sent: list[dict[str, Any]] = []
    for name in ("ann", "bo"):

        async def phone(call: ServiceCall, who: str = name) -> None:
            sent.append({"to": who, **call.data})

        hass.services.async_register("notify", f"mobile_app_{name}", phone)
    lights_on = async_mock_service(hass, "light", "turn_on")
    lights_off = async_mock_service(hass, "light", "turn_off")

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Neighborhood Watch",
        options={
            "first_look": [FIRST],
            "second_opinion": [SECOND],
            "paid_models": [],
            "use_dark": False,
        },
        subentries_data=[
            camera_sub("Garage", "garage", "binary_sensor.garage_motion", house=True, unsure_alerts=True,
                       ai_notes="The bins are at the left edge.",
                       deterrent_lights=["light.garage_flood", "light.porch"], deterrent_minutes=2),
            camera_sub("Yard", "yard", "binary_sensor.yard_motion"),
            animal_sub("Luna", priority=True, pattern="blotchy", base="white", known_last_seen=None),
            animal_sub("Milo"),
            species_sub("Raccoon", alert_scope="any", critical_switch=True, pest=True),
            species_sub("Opossum", alert_scope="cameras", alert_cameras=["garage"]),
            person_sub("Ann", missing_alerts=True, quiet_zones=["zone.work"]),
            person_sub("Bo"),
        ],
    )
    entry.add_to_hass(hass)
    ai = FakeAI()

    async def fake_image(hass, entity_id, timeout=10, width=None, height=None):
        return Image("image/jpeg", _jpeg())

    with patch(
        "custom_components.neighborhood_watch.engine.camera_component.async_get_image",
        side_effect=fake_image,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        hass.services.async_register("ai_task", "generate_data", ai.handle, supports_response=SupportsResponse.ONLY)
        yield {
            "entry": entry,
            "ai": ai,
            "sent": sent,
            "on": lights_on,
            "off": lights_off,
            "events": async_capture_events(hass, EVENT_SIGHTING),
            "watch": entry.runtime_data,
        }


async def add_alert(hass: HomeAssistant, watch, **alert: Any) -> dict[str, Any]:
    """As Create alert on the sidebar page saves one (the integration reloads)."""
    from custom_components.neighborhood_watch import alertlist

    w = watch["entry"].runtime_data
    made = alertlist.clean(alert, [c.slug for c in w.cameras.values()], [r.subentry_id for r in w.recipients])
    w.async_save_options({"alert_list": [*w.alert_list, made]})
    await hass.async_block_till_done()
    return made


def _jpeg() -> bytes:
    from io import BytesIO

    from PIL import Image as PILImage

    buffer = BytesIO()
    PILImage.new("RGB", (64, 48), (90, 90, 90)).save(buffer, "JPEG")
    return buffer.getvalue()


def kinds(hass):
    """Wildlife tracked on the hub: {kind: {where, tonight, week, pest, ...}}."""
    return state(hass, "sensor.neighborhood_watch_wildlife").attributes["kinds"]


def camera_options(entry, name):
    return next(d for d in entry.options["cameras"].values() if d["name"] == name)


def state(hass, entity_id):
    s = hass.states.get(entity_id)
    assert s is not None, f"{entity_id} missing"
    return s


async def _with_detector(hass, watch, mode, aioclient_mock, animal=0.0):
    entry = watch["entry"]
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "detector_url": "http://vision:8765", "detector_mode": mode}
    )
    await hass.async_block_till_done()
    detections = [{"label": "animal", "confidence": animal, "box": [1, 2, 3, 4]}] if animal else []
    aioclient_mock.post("http://vision:8765/detect", json={"width": 64, "height": 48, "ms": 5, "device": "CPU", "detections": detections})
    aioclient_mock.get("http://vision:8765/inbox", json={"items": []})  # nothing boxed or named on its page
    aioclient_mock.get("http://vision:8765/boxes", json={"total": 0, "items": []})


async def _with_naming_detector(hass, watch, aioclient_mock, name, conf, sure, mode=None):
    entry = watch["entry"]
    options = {**entry.options, "detector_url": "http://vision:8765", "detector_mode": "shadow"}
    if mode:
        options["local_naming"] = mode
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.async_block_till_done()
    box = {"label": "animal", "name": name, "names": {name: conf}, "confidence": conf, "box": [8, 6, 32, 24]}
    aioclient_mock.post(
        "http://vision:8765/detect",
        json={"width": 64, "height": 48, "ms": 5, "device": "GPU", "detections": [box]},
    )
    aioclient_mock.get(
        "http://vision:8765/health", json={"ok": True, "model": "trained-5", "names": [name], "sure": sure}
    )
