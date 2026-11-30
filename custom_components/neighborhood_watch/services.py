"""The integration's actions."""
from __future__ import annotations

from typing import Any

import aiohttp

try:  # Home Assistant 2026.10 replaced voluptuous with probatio (same API).
    import probatio as vol
except ImportError:  # pragma: no cover - older Home Assistant
    import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN
from .engine import AnimalConfig, CameraConfig, WatchEngine

LEVELS = vol.In(["high", "medium", "low"])


def async_register_services(hass: HomeAssistant) -> None:
    def engine() -> WatchEngine:
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            if isinstance(getattr(entry, "runtime_data", None), WatchEngine):
                return entry.runtime_data
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_loaded")

    def camera(watch: WatchEngine, ref: Any, required: bool = True) -> CameraConfig | None:
        if not ref:
            if required:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="unknown_camera", translation_placeholders={"camera": "(none)"}
                )
            return None
        cam = watch.camera_by_ref(str(ref))
        if cam is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unknown_camera",
                translation_placeholders={"camera": str(ref)},
            )
        return cam

    def animal(watch: WatchEngine, ref: Any) -> AnimalConfig:
        found = watch.animal_by_name(str(ref or ""))
        if found is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unknown_animal",
                translation_placeholders={"animal": str(ref)},
            )
        return found

    async def identify(call: ServiceCall) -> ServiceResponse:
        watch = engine()
        cam = camera(watch, call.data["camera"])
        result = await watch.async_check(cam.slug, force=True)
        return result or {"animal": None}

    async def test_sighting(call: ServiceCall) -> ServiceResponse:
        watch = engine()
        cam = camera(watch, call.data["camera"])
        return watch.test_event(
            cam,
            call.data["animal"],
            call.data["confidence"],
            call.data["priority_candidate"],
        )

    async def mark_wrong(call: ServiceCall) -> ServiceResponse:
        watch = engine()
        return await watch.async_mark_wrong(
            animal(watch, call.data["animal"]), camera(watch, call.data.get("camera"), False)
        )

    async def set_reference_photo(call: ServiceCall) -> None:
        watch = engine()
        result = await watch.async_set_reference(
            animal(watch, call.data["animal"]), camera(watch, call.data.get("camera"), False)
        )
        if result == "no_photo":
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_photo")
        if result == "snapshot_failed":
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="snapshot_failed",
                translation_placeholders={"camera": call.data["camera"]},
            )

    async def undo_last(call: ServiceCall) -> ServiceResponse:
        return await engine().async_undo_last()

    async def mark(call: ServiceCall) -> ServiceResponse:
        return await engine().async_mark(
            call.data["sighting_id"], call.data.get("box"), skip=call.data.get("skip", False)
        )

    async def correct(call: ServiceCall) -> ServiceResponse:
        watch = engine()
        return await watch.async_correct(
            call.data.get("sighting_id"),
            camera(watch, call.data.get("camera"), False),
            call.data["answer"],
        )

    async def scan(call: ServiceCall) -> ServiceResponse:
        watch = engine()
        try:
            sid = await watch.async_scan(
                call.data["folder"], call.data.get("identify", True), call.data.get("limit", 50)
            )
        except ValueError as err:
            if str(err) == "no_detector":  # a setting to fix, not a failure
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_detector") from err
            raise _scan_failed(err) from err
        except (TimeoutError, OSError, aiohttp.ClientError) as err:
            raise _scan_failed(err) from err
        return {"scan_id": sid}

    def _scan_failed(err: Exception) -> HomeAssistantError:
        """The detector couldn't be reached or refused the scan."""
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="scan_failed",
            translation_placeholders={"error": str(err) or type(err).__name__},
        )

    async def add_note(call: ServiceCall) -> ServiceResponse:
        watch = engine()
        cam = camera(watch, call.data.get("camera"), required=False)
        if cam is None and not call.data.get("animal"):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="note_needs_target")
        if cam is None and watch.animal_by_name(call.data["animal"]) is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unknown_animal",
                translation_placeholders={"animal": str(call.data["animal"])},
            )
        where = watch.add_note(call.data["note"], cam, call.data.get("animal"))
        return {"added_to": where}

    async def move_training_data(call: ServiceCall) -> ServiceResponse:
        moved = await engine().async_move_training_data(call.data.get("from"))
        return {"moved": moved}

    async def build_summary(call: ServiceCall) -> ServiceResponse:
        summary = engine().build_summary()
        return {"text": summary.text, "lines": summary.lines}

    hass.services.async_register(
        DOMAIN,
        "move_training_data",
        move_training_data,
        vol.Schema({vol.Optional("from"): vol.All(cv.ensure_list, [cv.string])}),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "add_note",
        add_note,
        vol.Schema(
            {
                vol.Optional("camera"): cv.string,
                vol.Optional("animal"): cv.string,
                vol.Required("note"): vol.All(cv.string, str.strip, vol.Length(min=1)),
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "identify",
        identify,
        vol.Schema({vol.Required("camera"): cv.string}),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "test_sighting",
        test_sighting,
        vol.Schema(
            {
                vol.Required("camera"): cv.string,
                vol.Required("animal"): cv.string,
                vol.Optional("confidence", default="medium"): LEVELS,
                vol.Optional("priority_candidate", default="auto"): vol.In(["auto", "yes", "no"]),
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "mark_wrong",
        mark_wrong,
        vol.Schema({vol.Required("animal"): cv.string, vol.Optional("camera"): cv.string}),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "set_reference_photo",
        set_reference_photo,
        vol.Schema({vol.Required("animal"): cv.string, vol.Optional("camera"): cv.string}),
    )
    hass.services.async_register(
        DOMAIN, "undo_last_answer", undo_last, vol.Schema({}), supports_response=SupportsResponse.OPTIONAL
    )
    hass.services.async_register(
        DOMAIN,
        "mark_animal",
        mark,
        vol.Schema(
            {
                vol.Required("sighting_id"): cv.string,
                vol.Optional("box"): vol.All(cv.ensure_list, vol.Length(min=4, max=4), [vol.Coerce(float)]),
                vol.Optional("skip"): cv.boolean,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "correct",
        correct,
        vol.Schema(
            {
                vol.Required("answer"): cv.string,
                vol.Optional("sighting_id"): cv.string,
                vol.Optional("camera"): cv.string,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "scan",
        scan,
        vol.Schema(
            {
                vol.Required("folder"): cv.string,
                vol.Optional("identify", default=True): cv.boolean,
                vol.Optional("limit", default=50): vol.All(vol.Coerce(int), vol.Range(min=0, max=1000)),
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "build_summary",
        build_summary,
        vol.Schema({}),
        supports_response=SupportsResponse.OPTIONAL,
    )
