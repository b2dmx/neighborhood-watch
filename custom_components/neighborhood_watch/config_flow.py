"""Onboarding, settings (Configure), and the Add animal / Edit animal flows.

Onboarding walks through: which AI models look (and in what order), when to watch, which
animals are pests, which cameras (each pre-filled from its own device's motion and
person/vehicle sensors), who gets alerts, then the animals one by one. Animals are subentries (each a device with its own page); cameras and
people are managed under Configure → Cameras / People.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from collections.abc import Mapping
from typing import Any
from uuid import uuid4

try:  # Home Assistant 2026.10 replaced voluptuous with probatio (same API).
    import probatio as vol
except ImportError:  # pragma: no cover - older Home Assistant
    import voluptuous as vol

import aiohttp

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryData,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    DateTimeSelector,
    EntitySelector,
    EntitySelectorConfig,
    FileSelector,
    FileSelectorConfig,
    MediaSelector,
    MediaSelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    ObjectSelector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
    TimeSelector,
)
from homeassistant.util import dt as dt_util, slugify

from . import logic
from .const import (
    BUILTIN_KEYS,
    CONF_ALERT_AT,
    CONF_ALERTS,
    CONF_BUTTONS,
    CONF_REVIEW_PAGE,
    CONF_CRITICAL_AT,
    CONF_CRITICAL_EXCEPT,
    CONF_CRITICAL_SOUND,
    CONF_CRITICAL_VOLUME,
    CONF_DATASET,
    CONF_DATASET_FULL,
    CONF_DATASET_DIR,
    CONF_DATASET_GB,
    CONF_DETECTOR_MIN,
    CONF_DETECTOR_MODE,
    CONF_LOCAL_NAMING,
    LOCAL_FILL,
    LOCAL_FIRST,
    LOCAL_OFF,
    CONF_DETECTOR_URL,
    DETECTOR_SHADOW,
    DETECTOR_SKIP,
    CONF_DETER_LIGHTS,
    CONF_DETER_MINUTES,
    CONF_DETER_SOUND,
    CONF_AI_NOTES,
    CONF_ALWAYS,
    COMMON_WILDLIFE,
    DEFAULT_WILDLIFE_PICKS,
    CONF_INTERVAL,
    CONF_MIN_CONFIDENCE,
    CONF_EARLY_ALERT,
    CONF_HEDGE_SECONDS,
    CONF_PAGE_PASSWORD,
    CONF_PAGE_SETTINGS,
    EARLY_ALERT_MODES,
    CONF_MISSING_ALERTS,
    CONF_MUTED,
    CONF_NOTIFY,
    CONF_PERSON,
    CONF_PESTS,
    CONF_CAMERAS,
    CONF_PEOPLE,
    CONF_QUIET_END,
    CONF_QUIET_MODE,
    CONF_QUIET_START,
    CONF_QUIET_ZONES,
    QUIET_NONE,
    QUIET_NORMAL,
    CONF_ABSENT_DAYS,
    CONF_ADDED,
    CONF_ALWAYS_STRICT,
    CONF_APPEARANCE,
    CONF_SPRITE,
    SPRITE_PRESETS,
    CONF_BASE,
    CONF_CAMERA,
    CONF_COOLDOWN,
    CONF_DESCRIPTION,
    CONF_EXTRA_RULES,
    CONF_FIRST_LOOK,
    CONF_INSTRUCTIONS,
    CONF_MAIN_END,
    CONF_MAIN_START,
    CONF_KNOWN_LAST_SEEN,
    CONF_KNOWN_LOCATION,
    CONF_MISSING_COOLDOWN,
    CONF_NAME,
    CONF_NIGHT_END,
    CONF_NIGHT_START,
    CONF_ON_CAMERA_MINUTES,
    CONF_PAID,
    CONF_PATTERN,
    CONF_PRIORITY,
    CONF_PRIORITY_COOLDOWN,
    CONF_PUBLIC_URL,
    CONF_REFERENCE_PHOTOS,
    CONF_REFERENCE_UPLOAD,
    CONF_REMOVE_REFERENCE,
    CONF_REOPENED_BY,
    CONF_SECOND_OPINION,
    CONF_SKIP_WHEN,
    CONF_SLUG,
    CONF_SPECIES,
    CONF_SUMMARY_TIME,
    CONF_TIPS,
    CONF_TRIGGERS,
    CONF_USE_DARK,
    CONF_WILDLIFE,
    DEFAULT_OPTIONS,
    DOMAIN,
    NAME,
    SUBENTRY_ANIMAL,
)
from .engine import remove_file, reference_file, save_reference
from .entity import phone_device

# --- selectors ------------------------------------------------------------------------

AI_MODELS = EntitySelector(EntitySelectorConfig(domain="ai_task", multiple=True, reorder=True))
CAMERA = EntitySelector(EntitySelectorConfig(domain="camera"))
CAMERAS = EntitySelector(EntitySelectorConfig(domain="camera", multiple=True))
BINARY_SENSORS = EntitySelector(
    EntitySelectorConfig(domain=["binary_sensor", "input_boolean"], multiple=True)
)
LONG_TEXT = TextSelector(TextSelectorConfig(multiline=True))
TEXT = TextSelector()
PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
TIME = TimeSelector()
BOOL = BooleanSelector()
PATTERN = SelectSelector(
    SelectSelectorConfig(options=list(logic.PATTERNS), translation_key="pattern")
)
BASE = SelectSelector(SelectSelectorConfig(options=list(logic.BASES), translation_key="base"))
WILDLIFE = SelectSelector(
    SelectSelectorConfig(options=list(logic.DEFAULT_WILDLIFE), multiple=True, custom_value=True)
)
PHOTO = FileSelector(FileSelectorConfig(accept="image/jpeg,image/png,image/webp,image/heic,image/heif,.heic,.heif"))
LIGHTS = EntitySelector(EntitySelectorConfig(domain=["light", "switch"], multiple=True))
SOUND = MediaSelector(MediaSelectorConfig())
PERSON = EntitySelector(EntitySelectorConfig(domain="person"))
ZONES = EntitySelector(EntitySelectorConfig(domain="zone", multiple=True))
CONFIDENCE = SelectSelector(
    SelectSelectorConfig(options=[logic.LOW, logic.MEDIUM, logic.HIGH], translation_key="confidence")
)
PESTS = SelectSelector(
    SelectSelectorConfig(
        options=[n for n, (_, pest, _) in COMMON_WILDLIFE.items() if pest] + ["Coyote", "Bear"],
        multiple=True,
        custom_value=True,
    )
)
QUIET_MODE = SelectSelector(
    SelectSelectorConfig(options=[QUIET_NORMAL, QUIET_NONE], translation_key="quiet_mode")
)
VOLUME = NumberSelector(
    NumberSelectorConfig(min=0.1, max=1, step=0.1, mode=NumberSelectorMode.SLIDER)
)


def _minutes(high: float) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(
            min=0, max=high, step=0.5, unit_of_measurement="min", mode=NumberSelectorMode.BOX
        )
    )


def _number(low: float, high: float, unit: str) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(min=low, max=high, step=1, unit_of_measurement=unit, mode=NumberSelectorMode.BOX)
    )


# --- shared schema pieces ----------------------------------------------------------------

# Collapsible groups on the long forms. Only the form is grouped: the values are flattened
# again before they are checked and saved, so stored settings keep their flat keys.
CAMERA_SECTIONS = ("timing", "critical_alerts", "deterrent")
PERSON_SECTIONS = ("critical_alerts", "mutes", "quiet")
ANIMAL_SECTIONS = ("looks", "rules", "last_seen")
MODELS_SECTIONS = ("first_model_hours",)
SCHEDULE_SECTIONS = ("more",)
CATCH_ALL_SECTIONS = ("unknown", "other", "motion")  # pests have their own page
DETECTOR_SECTIONS = ("fine_tuning", "page")
# How much to rely on the local detector: choice -> (mode, use of its names).
CONF_DETECTOR_USE = "detector_use"
USE_SAVE = "save"
DETECTOR_USES = {
    "watch": (DETECTOR_SHADOW, LOCAL_OFF),
    "backup": (DETECTOR_SHADOW, LOCAL_FILL),
    "names": (DETECTOR_SHADOW, LOCAL_FIRST),
    USE_SAVE: (DETECTOR_SKIP, LOCAL_FIRST),
}


def _section(fields: dict[Any, Any], collapsed: bool = True) -> section:
    return section(vol.Schema(fields), {"collapsed": collapsed})


def _flatten(user_input: Mapping[str, Any], sections: tuple[str, ...]) -> dict[str, Any]:
    """A form's answers with its sections' fields lifted back to the top level."""
    flat = {k: v for k, v in user_input.items() if k not in sections}
    for key in sections:
        flat.update(user_input.get(key) or {})
    return flat


def _where(cameras: list[SelectOptionDict]) -> SelectSelector:
    """A camera picker for Alert at / Critical at: "All cameras" or chosen ones; empty = none."""
    return SelectSelector(
        SelectSelectorConfig(
            options=[SelectOptionDict(value=logic.EVERY, label="All cameras"), *cameras],
            multiple=True,
        )
    )


def _names(names: list[str]) -> SelectSelector:
    return SelectSelector(SelectSelectorConfig(options=names, multiple=True, custom_value=True))


def _alert_fields(values: Mapping[str, Any], cameras: list[SelectOptionDict], prefix: str = "") -> dict:
    return {
        vol.Optional(f"{prefix}{CONF_ALERT_AT}", default=list(values.get(f"{prefix}{CONF_ALERT_AT}", [logic.EVERY]))): _where(cameras),
        vol.Optional(f"{prefix}{CONF_CRITICAL_AT}", default=list(values.get(f"{prefix}{CONF_CRITICAL_AT}", []))): _where(cameras),
    }


def _alert_data(user_input: Mapping[str, Any], prefix: str = "") -> dict[str, list[str]]:
    """Critical overrides "don't alert", so its cameras are also alert cameras."""
    alert = list(user_input.get(f"{prefix}{CONF_ALERT_AT}") or [])
    critical = list(user_input.get(f"{prefix}{CONF_CRITICAL_AT}") or [])
    if logic.EVERY in critical:
        critical = [logic.EVERY]
    if logic.EVERY in alert or logic.EVERY in critical:
        alert = [logic.EVERY]
    else:
        alert += [c for c in critical if c not in alert]
    return {f"{prefix}{CONF_ALERT_AT}": alert, f"{prefix}{CONF_CRITICAL_AT}": critical}


NEW = "add_new"  # the "+ Add ..." choice; camera and person ids are uuid hex


def _camera_label(hass: HomeAssistant, camera: str) -> str:
    """A camera entity's friendly name, or its entity id when it has no state."""
    state = hass.states.get(camera)
    return state.name if state else camera


def _camera_options(entry: ConfigEntry, exclude: str | None = None) -> list[SelectOptionDict]:
    return [
        SelectOptionDict(value=d[CONF_SLUG], label=d[CONF_NAME])
        for cid, d in (entry.options.get(CONF_CAMERAS) or {}).items()
        if cid != exclude
    ]


def _subjects(entry: ConfigEntry) -> list[str]:
    """Everything an alert can be about: named animals, pests and the catch-alls."""
    named = [
        s.data.get(CONF_NAME) or s.title
        for s in entry.subentries.values()
        if s.subentry_type == SUBENTRY_ANIMAL
    ]
    pests = [p for p in entry.options.get(CONF_PESTS) or [] if p.lower() not in {n.lower() for n in named}]
    return [*named, *pests, *BUILTIN_KEYS]


def _pick(values: list[str], names: list[str]) -> list[str]:
    """Stored lower-case names shown with their proper spelling."""
    by_key = {n.lower(): n for n in names}
    return [by_key.get(v.lower(), v) for v in values]


def _detector_use(values: Mapping[str, Any]) -> str:
    """The one choice shown for the two stored settings."""
    if values.get(CONF_DETECTOR_MODE) == DETECTOR_SKIP:
        return USE_SAVE
    naming = values.get(CONF_LOCAL_NAMING, LOCAL_FIRST)
    return next(use for use, (mode, name) in DETECTOR_USES.items() if mode == DETECTOR_SHADOW and name == naming)


def _detector_use_data(choice: str, values: Mapping[str, Any]) -> dict[str, str]:
    """The stored settings for a choice. Leaving the choice as it was changes neither (an
    older mix of the two stays as it is)."""
    if choice == _detector_use(values):
        return {}
    mode, naming = DETECTOR_USES[choice]
    return {CONF_DETECTOR_MODE: mode, CONF_LOCAL_NAMING: naming}


def _models_schema(values: Mapping[str, Any], onboarding: bool = False) -> vol.Schema:
    """Onboarding asks only for the two lists; paid models and the first model's hours
    keep their defaults until Configure → AI and detector → AI models."""
    fields: dict[Any, Any] = {
        vol.Required(CONF_FIRST_LOOK, default=values.get(CONF_FIRST_LOOK, [])): AI_MODELS,
        vol.Optional(CONF_SECOND_OPINION, default=values.get(CONF_SECOND_OPINION, [])): AI_MODELS,
    }
    if not onboarding:
        fields[vol.Optional(CONF_PAID, default=values.get(CONF_PAID, []))] = AI_MODELS
        fields[vol.Required(CONF_HEDGE_SECONDS, default=values.get(CONF_HEDGE_SECONDS, 10))] = _number(0, 25, "s")
        fields[vol.Required("first_model_hours", default={})] = _section(
            {
                vol.Optional(
                    CONF_MAIN_START, description={"suggested_value": values.get(CONF_MAIN_START) or None}
                ): TIME,
                vol.Optional(
                    CONF_MAIN_END, description={"suggested_value": values.get(CONF_MAIN_END) or None}
                ): TIME,
            }
        )
    return vol.Schema(fields)


def _schedule_schema(values: Mapping[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_NIGHT_START, default=values[CONF_NIGHT_START]): TIME,
            vol.Required(CONF_NIGHT_END, default=values[CONF_NIGHT_END]): TIME,
            vol.Required(CONF_USE_DARK, default=values[CONF_USE_DARK]): BOOL,
            vol.Required(CONF_ALWAYS, default=values.get(CONF_ALWAYS, False)): BOOL,
            vol.Required("more", default={}): _section(
                {
                    vol.Required(CONF_SUMMARY_TIME, default=values[CONF_SUMMARY_TIME]): TIME,
                    vol.Required(CONF_ON_CAMERA_MINUTES, default=values[CONF_ON_CAMERA_MINUTES]): _number(1, 120, "min"),
                }
            ),
        }
    )


def _validate_models(user_input: Mapping[str, Any]) -> dict[str, str]:
    if not user_input.get(CONF_FIRST_LOOK):
        return {CONF_FIRST_LOOK: "first_look_required"}
    if set(user_input[CONF_FIRST_LOOK]) & set(user_input.get(CONF_SECOND_OPINION) or []):
        return {CONF_SECOND_OPINION: "same_model"}
    return {}


async def _detector_answers(hass: HomeAssistant, url: str) -> bool:
    """The vision service at `url` answers its health check."""
    try:
        async with asyncio.timeout(10), async_get_clientsession(hass).get(f"{url}/health") as response:
            return response.status < 400
    except (TimeoutError, aiohttp.ClientError, ValueError):
        return False


def suggest_camera(hass: HomeAssistant, camera_entity: str) -> dict[str, Any]:
    """Name and sensors from the camera's own device: motion/animal sensors trigger a
    check; person/vehicle sensors skip it."""
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    entry = ent_reg.async_get(camera_entity)
    name = ""
    triggers: list[str] = []
    skip: list[str] = []
    if entry and entry.device_id:
        device = dev_reg.async_get(entry.device_id)
        if device:
            name = device.name_by_user or device.name or ""
        for other in er.async_entries_for_device(ent_reg, entry.device_id):
            if other.domain != "binary_sensor" or other.disabled_by:
                continue
            label = f"{other.entity_id} {other.original_name or ''} {other.translation_key or ''}".lower()
            if "person" in label or "vehicle" in label:
                skip.append(other.entity_id)
            elif "animal" in label or "motion" in label:
                triggers.append(other.entity_id)
    if not name:
        state = hass.states.get(camera_entity)
        name = state.name if state else camera_entity.split(".", 1)[1].replace("_", " ").title()
    return {CONF_NAME: name, CONF_TRIGGERS: triggers, CONF_SKIP_WHEN: skip}


def _sensors_note(values: Mapping[str, Any]) -> dict[str, str]:
    """The camera page's {sensors} placeholder: a hint when nothing starts a check."""
    if values.get(CONF_TRIGGERS) or values.get(CONF_INTERVAL):
        return {"sensors": ""}
    return {
        "sensors": "\n\nNo motion or animal sensors were found for this camera. Pick one below, "
        "or open Timing and set Also check every so it is checked on a timer."
    }


def _camera_schema(
    values: Mapping[str, Any],
    others: list[SelectOptionDict],
    include_camera: bool,
    subjects: list[str] | None = None,
    onboarding: bool = False,
) -> vol.Schema:
    """In onboarding the two special cooldowns are left out (they start at 0, off)."""
    fields: dict[Any, Any] = {}
    if include_camera:
        fields[vol.Required(CONF_CAMERA, default=values.get(CONF_CAMERA))] = CAMERA
    fields.update(
        {
            vol.Required(CONF_NAME, default=values.get(CONF_NAME, "")): TEXT,
            vol.Optional(CONF_TRIGGERS, default=values.get(CONF_TRIGGERS, [])): BINARY_SENSORS,
            vol.Optional(CONF_SKIP_WHEN, default=values.get(CONF_SKIP_WHEN, [])): BINARY_SENSORS,
            vol.Optional(
                CONF_AI_NOTES, description={"suggested_value": values.get(CONF_AI_NOTES) or None}
            ): LONG_TEXT,
        }
    )
    timing: dict[Any, Any] = {
        vol.Required(CONF_COOLDOWN, default=values.get(CONF_COOLDOWN, 3)): _minutes(120),
    }
    if not onboarding:
        timing[vol.Required(CONF_PRIORITY_COOLDOWN, default=values.get(CONF_PRIORITY_COOLDOWN, 0))] = _minutes(240)
        timing[vol.Required(CONF_MISSING_COOLDOWN, default=values.get(CONF_MISSING_COOLDOWN, 0))] = _minutes(60)
    if others:
        timing[vol.Optional(CONF_REOPENED_BY, default=values.get(CONF_REOPENED_BY, []))] = SelectSelector(
            SelectSelectorConfig(options=others, multiple=True)
        )
    timing[vol.Required(CONF_INTERVAL, default=values.get(CONF_INTERVAL, 0))] = _minutes(240)
    fields[vol.Required("timing", default={})] = _section(timing)
    if subjects:
        fields[vol.Required("critical_alerts", default={})] = _section(
            {
                vol.Optional(
                    CONF_CRITICAL_EXCEPT,
                    default=_pick(list(values.get(CONF_CRITICAL_EXCEPT) or []), subjects),
                ): _names(subjects)
            }
        )
    fields[vol.Required("deterrent", default={})] = _section(
        {
            vol.Optional(CONF_DETER_LIGHTS, default=values.get(CONF_DETER_LIGHTS, [])): LIGHTS,
            vol.Required(CONF_DETER_MINUTES, default=values.get(CONF_DETER_MINUTES, 2)): _minutes(60),
            vol.Optional(
                CONF_DETER_SOUND, description={"suggested_value": values.get(CONF_DETER_SOUND)}
            ): SOUND,
        }
    )
    return vol.Schema(fields)


def _camera_data(user_input: Mapping[str, Any], slug: str, camera: str) -> dict[str, Any]:
    return {
        CONF_CAMERA: camera,
        CONF_NAME: user_input[CONF_NAME].strip(),
        CONF_SLUG: slug,
        CONF_TRIGGERS: user_input.get(CONF_TRIGGERS, []),
        CONF_SKIP_WHEN: user_input.get(CONF_SKIP_WHEN, []),
        CONF_COOLDOWN: user_input.get(CONF_COOLDOWN, 3),
        CONF_PRIORITY_COOLDOWN: user_input.get(CONF_PRIORITY_COOLDOWN, 0),
        CONF_MISSING_COOLDOWN: user_input.get(CONF_MISSING_COOLDOWN, 0),
        CONF_REOPENED_BY: user_input.get(CONF_REOPENED_BY, []),
        CONF_INTERVAL: user_input.get(CONF_INTERVAL, 0),
        CONF_CRITICAL_EXCEPT: [n.lower() for n in user_input.get(CONF_CRITICAL_EXCEPT) or []],
        CONF_AI_NOTES: (user_input.get(CONF_AI_NOTES) or "").strip(),
        CONF_DETER_LIGHTS: user_input.get(CONF_DETER_LIGHTS, []),
        CONF_DETER_MINUTES: user_input.get(CONF_DETER_MINUTES, 2),
        CONF_DETER_SOUND: user_input.get(CONF_DETER_SOUND) or None,
    }


def _species(known: list[str]) -> SelectSelector:
    """Cat, Dog and any kind already in use; any other kind can be typed."""
    kinds = list(dict.fromkeys(["cat", "dog", *(k.strip().lower() for k in known if k and k.strip())]))
    return SelectSelector(
        SelectSelectorConfig(
            options=[SelectOptionDict(value=k, label=k.title()) for k in kinds],
            custom_value=True,
            mode=SelectSelectorMode.DROPDOWN,
        )
    )


def _animal_schema(
    values: Mapping[str, Any],
    cameras: list[SelectOptionDict],
    *,
    reconfigure: bool,
    onboarding: bool,
    species: list[str] | None = None,
) -> vol.Schema:
    """Name, kind, look and photo up top; the finer points in sections. In onboarding the
    name may be left empty, which finishes the step."""
    kind = (values.get(CONF_SPECIES) or "cat").strip().lower()
    last_seen = values.get(CONF_KNOWN_LAST_SEEN)
    if onboarding and not values:  # a fresh form: most animals set up have been seen lately
        last_seen = dt_util.now().strftime("%Y-%m-%d %H:%M:%S")
    fields: dict[Any, Any] = {
        (vol.Optional if onboarding else vol.Required)(
            CONF_NAME, description={"suggested_value": values.get(CONF_NAME)}
        ): TEXT,
        vol.Required(CONF_SPECIES, default=kind): _species([*(species or []), kind]),
        vol.Optional(CONF_DESCRIPTION, description={"suggested_value": values.get(CONF_DESCRIPTION)}): LONG_TEXT,
        vol.Optional(CONF_REFERENCE_UPLOAD): PHOTO,
    }
    if reconfigure:
        fields[vol.Required(CONF_REMOVE_REFERENCE, default=False)] = BOOL
    # The look the card draws it with: a ready-made coat or breed.
    fields[vol.Optional(CONF_SPRITE, description={"suggested_value": values.get(CONF_SPRITE)})] = SelectSelector(
        SelectSelectorConfig(options=list(SPRITE_PRESETS), mode=SelectSelectorMode.DROPDOWN, translation_key="sprite")
    )
    fields[vol.Required("looks", default={})] = _section(
        {
            vol.Optional(CONF_TIPS, description={"suggested_value": values.get(CONF_TIPS)}): LONG_TEXT,
            vol.Optional(
                CONF_APPEARANCE, description={"suggested_value": values.get(CONF_APPEARANCE)}
            ): ObjectSelector(),
        }
    )
    # Where it alerts first; the coat checks only apply to a priority animal, so they sit
    # right under it.
    fields[vol.Required("rules", default={})] = _section(
        {
            **_alert_fields(values, cameras),
            vol.Required(CONF_PRIORITY, default=values.get(CONF_PRIORITY, False)): BOOL,
            vol.Required(CONF_PATTERN, default=values.get(CONF_PATTERN, "na")): PATTERN,
            vol.Required(CONF_BASE, default=values.get(CONF_BASE, "na")): BASE,
            vol.Required(CONF_ALWAYS_STRICT, default=values.get(CONF_ALWAYS_STRICT, False)): BOOL,
        }
    )
    fields[vol.Required("last_seen", default={})] = _section(
        {
            vol.Optional(
                CONF_KNOWN_LAST_SEEN, description={"suggested_value": last_seen}
            ): DateTimeSelector(),
            vol.Optional(
                CONF_KNOWN_LOCATION, description={"suggested_value": values.get(CONF_KNOWN_LOCATION)}
            ): TEXT,
        },
        collapsed=False,  # left empty, a new animal only counts once both models agree
    )
    return vol.Schema(fields)


def _animal_data(user_input: Mapping[str, Any], slug: str, added: str) -> dict[str, Any]:
    return {
        CONF_NAME: user_input[CONF_NAME].strip(),
        CONF_SLUG: slug,
        CONF_SPECIES: (user_input.get(CONF_SPECIES) or "").strip().lower() or "cat",
        CONF_DESCRIPTION: (user_input.get(CONF_DESCRIPTION) or "").strip(),
        CONF_TIPS: (user_input.get(CONF_TIPS) or "").strip(),
        CONF_PATTERN: user_input.get(CONF_PATTERN, "na"),
        CONF_BASE: user_input.get(CONF_BASE, "na"),
        CONF_APPEARANCE: user_input.get(CONF_APPEARANCE) or None,
        CONF_SPRITE: user_input.get(CONF_SPRITE) or None,
        CONF_PRIORITY: bool(user_input.get(CONF_PRIORITY)),
        # A priority animal has its own, stricter rules: Always strict is ignored for it.
        CONF_ALWAYS_STRICT: bool(user_input.get(CONF_ALWAYS_STRICT)) and not user_input.get(CONF_PRIORITY),
        **_alert_data(user_input),
        CONF_ADDED: added,
        CONF_KNOWN_LAST_SEEN: user_input.get(CONF_KNOWN_LAST_SEEN) or None,
        CONF_KNOWN_LOCATION: (user_input.get(CONF_KNOWN_LOCATION) or "").strip() or None,
    }


async def _store_upload(hass: HomeAssistant, file_id: str, slug: str) -> dict[str, str]:
    """Save an uploaded reference photo; an error for the form if it can't be read (an
    iPhone HEIC photo, for example)."""
    from homeassistant.components.file_upload import process_uploaded_file  # noqa: PLC0415

    def _process() -> None:
        with process_uploaded_file(hass, file_id) as path:
            save_reference(path, reference_file(hass, slug))

    try:
        await hass.async_add_executor_job(_process)
    except Exception:  # noqa: BLE001 - any unreadable picture
        return {CONF_REFERENCE_UPLOAD: "photo_unreadable"}
    return {}


def _writable(folder: str) -> bool:
    """The training folder exists (made if need be) and a file can be written there."""
    try:
        path = Path(folder)
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".neighborhood_watch_check"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError:
        return False
    return True


def _strict(values: Mapping[str, Any]) -> set[str]:
    """Which of Priority / Always strict are on (Always strict is ignored for a priority animal)."""
    if values.get(CONF_PRIORITY):
        return {CONF_PRIORITY}
    return {CONF_ALWAYS_STRICT} if values.get(CONF_ALWAYS_STRICT) else set()


def _validate_animal(
    user_input: Mapping[str, Any],
    taken: set[str],
    second_opinion: bool,
    stored: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """`second_opinion` = a Second opinion model is set (priority and strict need one).
    `stored` = the animal's saved settings when editing: only switching one of those on is
    stopped, so an existing priority animal can still be edited."""
    name = (user_input.get(CONF_NAME) or "").strip()
    if not name:
        return {CONF_NAME: "name_required"}
    # Two names that make the same file name would share a reference photo.
    if name.lower() in taken or slugify(name) in {slugify(t) for t in taken}:
        return {CONF_NAME: "name_taken"}
    builtin = {k.lower() for k in BUILTIN_KEYS} | set(BUILTIN_KEYS.values())
    if logic.is_unknown(name) or name.lower() in ("none", "nothing", *builtin):
        return {CONF_NAME: "name_reserved"}
    if "|" in name:
        return {CONF_NAME: "name_pipe"}
    if not slugify(name):
        return {CONF_NAME: "name_letters"}
    appearance = user_input.get(CONF_APPEARANCE)
    if appearance and not isinstance(appearance, Mapping):
        return {CONF_APPEARANCE: "appearance_not_settings"}
    species = (user_input.get(CONF_SPECIES) or "cat").strip().lower()
    sprite = user_input.get(CONF_SPRITE)
    if (sprite or appearance) and species != "cat":
        # The sprites are all cats; the error goes on whichever field was filled in.
        return {(CONF_APPEARANCE if appearance and not sprite else CONF_SPRITE): "sprite_cats_only"}
    if _strict(user_input) - _strict(stored or {}) and not second_opinion:
        return {"base": "needs_second_opinion"}  # its fields sit in a folded section, so the form says it
    return {}


# --- onboarding ----------------------------------------------------------------------------


class NeighborhoodWatchConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1
    MINOR_VERSION = 4

    def __init__(self) -> None:
        self._options: dict[str, Any] = dict(DEFAULT_OPTIONS)
        self._pending_cameras: list[str] = []
        self._camera_values: dict[str, Any] = {}
        self._cameras: dict[str, dict[str, Any]] = {}
        self._people: dict[str, dict[str, Any]] = {}
        self._animals: list[ConfigSubentryData] = []
        self._phones_found = False

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return WatchOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_ANIMAL: AnimalSubentryFlow}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if not self.hass.states.async_entity_ids("ai_task"):
            return self.async_abort(reason="no_ai_task")
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten(user_input, MODELS_SECTIONS)
            errors = _validate_models(user_input)
            if not errors:
                self._options.update(user_input)
                # Watch hours and pests start at their usual values; both are in Configure.
                self._options[CONF_PESTS] = list(DEFAULT_WILDLIFE_PICKS)
                return await self.async_step_cameras()
        return self.async_show_form(
            step_id="user",
            data_schema=_models_schema(user_input or self._options, onboarding=True),
            errors=errors,
        )

    async def async_step_cameras(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._pending_cameras = list(user_input.get("cameras", []))
            return await self.async_step_camera()
        return self.async_show_form(
            step_id="cameras",
            data_schema=vol.Schema({vol.Optional("cameras", default=[]): CAMERAS}),
        )

    async def async_step_camera(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Confirm one camera at a time, pre-filled from its device."""
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten(user_input, CAMERA_SECTIONS)
            camera = self._camera_values[CONF_CAMERA]
            slug = slugify(user_input.get(CONF_NAME) or "")
            taken = {c[CONF_SLUG] for c in self._cameras.values()}
            if user_input.get("skip"):
                self._camera_values = {}  # picked by mistake: not set up
                user_input = None
            elif not slug:
                errors[CONF_NAME] = "name_required"
            elif slug in taken:
                errors[CONF_NAME] = "name_taken"
            else:
                self._cameras[uuid4().hex] = _camera_data(user_input, slug, camera)
                self._camera_values = {}
                user_input = None
        if not errors:
            if not self._pending_cameras:
                return await self.async_step_people()
            camera = self._pending_cameras.pop(0)
            self._camera_values = {CONF_CAMERA: camera, **suggest_camera(self.hass, camera)}
        others = self._onboarding_cameras()
        return self.async_show_form(
            step_id="camera",
            data_schema=_camera_schema(
                user_input or self._camera_values, others, include_camera=False, onboarding=True
            ).extend(
                {vol.Required("skip", default=False): BOOL}
            ),
            description_placeholders={
                "camera": _camera_label(self.hass, self._camera_values[CONF_CAMERA]),
                **_sensors_note(self._camera_values),
            },
            errors=errors,
        )

    async def async_step_people(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Phones that get alerts. Quiet zones and sounds are set per person later, under
        Configure → Alerts and people → People."""
        phones = [s for s in _notify_services(self.hass) if s.startswith("mobile_app_")]
        self._phones_found = bool(phones)
        names = _phone_names(self.hass)
        if user_input is not None or not phones:
            for service in (user_input or {}).get("phones", []):
                # Named after the Home Assistant person the phone belongs to, else the phone.
                person = _phone_person(self.hass, service)
                name = (
                    (person.name if person else None)
                    or names.get(service)
                    or service.removeprefix("mobile_app_").replace("_", " ").title()
                )
                self._people[uuid4().hex] = _recipient_data(
                    {
                        CONF_NAME: name,
                        CONF_PERSON: person.entity_id if person else None,
                        CONF_NOTIFY: service,
                        CONF_MISSING_ALERTS: True,
                    }
                )
            return await self.async_step_animal()
        return self.async_show_form(
            step_id="people",
            data_schema=vol.Schema(
                {
                    vol.Optional("phones", default=phones): SelectSelector(
                        SelectSelectorConfig(
                            options=[SelectOptionDict(value=s, label=names.get(s, s)) for s in phones],
                            multiple=True,
                        )
                    )
                }
            ),
        )

    async def async_step_animal(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Add animals one by one; leave the name empty to finish."""
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten(user_input, ANIMAL_SECTIONS)
            filled = any(
                user_input.get(k)
                for k in (
                    CONF_DESCRIPTION, CONF_REFERENCE_UPLOAD, CONF_SPRITE, CONF_TIPS, CONF_APPEARANCE,
                    CONF_PRIORITY, CONF_ALWAYS_STRICT, CONF_KNOWN_LOCATION,  # last seen starts filled in
                )
            ) or (
                (user_input.get(CONF_SPECIES) or "cat").strip().lower() != "cat"
                or user_input.get(CONF_PATTERN, "na") != "na"
                or user_input.get(CONF_BASE, "na") != "na"
            )
            if not (user_input.get(CONF_NAME) or "").strip() and not filled:
                return self._finish()  # an empty form finishes; a half-filled one asks for the name
            taken = {a["data"][CONF_NAME].lower() for a in self._animals}
            errors = _validate_animal(user_input, taken, bool(self._options.get(CONF_SECOND_OPINION)))
            if not errors:
                slug = slugify(user_input[CONF_NAME])
                if (upload := user_input.get(CONF_REFERENCE_UPLOAD)) and (
                    errors := await _store_upload(self.hass, upload, slug)
                ):
                    return self.async_show_form(
                        step_id="animal",
                        data_schema=_animal_schema(
                            user_input, self._onboarding_cameras(), reconfigure=False, onboarding=True,
                            species=self._species(),
                        ),
                        description_placeholders=self._animal_placeholders(),
                        errors=errors,
                    )
                self._animals.append(
                    ConfigSubentryData(
                        data=_animal_data(user_input, slug, dt_util.utcnow().isoformat()),
                        subentry_type=SUBENTRY_ANIMAL,
                        title=user_input[CONF_NAME].strip(),
                        unique_id=user_input[CONF_NAME].strip().lower(),
                    )
                )
                user_input = None
        return self.async_show_form(
            step_id="animal",
            data_schema=_animal_schema(
                user_input or {}, self._onboarding_cameras(), reconfigure=False, onboarding=True,
                species=self._species(),
            ),
            description_placeholders=self._animal_placeholders(),
            errors=errors,
        )

    def _animal_placeholders(self) -> dict[str, str]:
        """The animal step is the last one, so it also says what was left out earlier."""
        notes = []
        if not self._cameras:
            notes.append("No cameras were picked, so no checks run until one is added under Configure → Cameras.")
        if not self._people:
            notes.append(
                ("Nobody was picked to get alerts." if self._phones_found else
                 "No phones with the Home Assistant app were found, so nobody gets alerts yet.")
                + " Add people later under Configure → Alerts and people → People."
            )
        if not self._options.get(CONF_SECOND_OPINION):
            notes.append(
                "No Second opinion model was picked. Without one, priority and Always strict animals are "
                "never confirmed, and a new animal or one not seen for a while is never counted. Add one "
                "later under Configure → AI and detector → AI models."
            )
        return {"count": str(len(self._animals)), "notes": " ".join(notes)}

    def _species(self) -> list[str]:
        return [a["data"].get(CONF_SPECIES) or "" for a in self._animals]

    def _onboarding_cameras(self) -> list[SelectOptionDict]:
        return [SelectOptionDict(value=c[CONF_SLUG], label=c[CONF_NAME]) for c in self._cameras.values()]

    def _finish(self) -> ConfigFlowResult:
        return self.async_create_entry(
            title=NAME,
            data={},
            options={**self._options, CONF_CAMERAS: self._cameras, CONF_PEOPLE: self._people},
            subentries=self._animals,
        )


# --- settings --------------------------------------------------------------------------------


class WatchOptionsFlow(OptionsFlow):
    @property
    def _values(self) -> dict[str, Any]:
        return {**DEFAULT_OPTIONS, **self.config_entry.options}

    def _save(self, user_input: Mapping[str, Any]) -> ConfigFlowResult:
        return self.async_create_entry(data={**self._values, **user_input})

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="init",
            menu_options=["cameras", "schedule", "alerts_menu", "ai_menu"],
        )

    async def async_step_alerts_menu(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Who hears about what."""
        return self.async_show_menu(
            step_id="alerts_menu",
            menu_options=["people", "alerts", "pests", "catch_alls", "notifications"],
        )

    async def async_step_ai_menu(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """What looks at the photos, and what is kept of them."""
        return self.async_show_menu(
            step_id="ai_menu",
            menu_options=["models", "detector", "training", "identification"],
        )

    # --- cameras -------------------------------------------------------------------------

    async def async_step_cameras(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick a camera to edit, or add one."""
        cams = self._values.get(CONF_CAMERAS) or {}
        if user_input is not None:
            self._editing = None if user_input["camera"] == NEW else user_input["camera"]
            return await (self.async_step_camera_add() if self._editing is None else self.async_step_camera())
        choices = [
            SelectOptionDict(value=cid, label=d[CONF_NAME])
            for cid, d in sorted(cams.items(), key=lambda kv: kv[1][CONF_NAME].lower())
        ] + [SelectOptionDict(value=NEW, label="+ Add a camera")]  # label: fallback for the translation
        return self.async_show_form(
            step_id="cameras",
            data_schema=vol.Schema(
                {
                    vol.Required("camera"): SelectSelector(
                        SelectSelectorConfig(options=choices, mode=SelectSelectorMode.LIST, translation_key="camera_choice")
                    )
                }
            ),
        )

    async def async_step_camera_add(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            cams = self._values.get(CONF_CAMERAS) or {}
            if any(d.get(CONF_CAMERA) == user_input[CONF_CAMERA] for d in cams.values()):
                errors[CONF_CAMERA] = "camera_taken"
            else:
                self._new_camera = user_input[CONF_CAMERA]
                return await self.async_step_camera()
        return self.async_show_form(
            step_id="camera_add", data_schema=vol.Schema({vol.Required(CONF_CAMERA): CAMERA}), errors=errors
        )

    async def async_step_camera(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """One camera's settings (pre-filled from its device when it's new)."""
        cams = dict(self._values.get(CONF_CAMERAS) or {})
        editing = self._editing
        current = cams[editing] if editing else {CONF_CAMERA: self._new_camera, **suggest_camera(self.hass, self._new_camera)}
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten(user_input, CAMERA_SECTIONS)
            if editing and user_input.get("remove"):
                gone = cams.pop(editing)[CONF_SLUG]
                # Other cameras it reopened no longer wait on it.
                cams = {
                    cid: {**d, CONF_REOPENED_BY: [s for s in d.get(CONF_REOPENED_BY) or [] if s != gone]}
                    for cid, d in cams.items()
                }
                return self._save({CONF_CAMERAS: cams})
            # A renamed camera keeps its slug, but its new name must not read as another's.
            name = (user_input.get(CONF_NAME) or "").strip()
            name_slug = slugify(name)
            slug = current[CONF_SLUG] if editing else name_slug
            taken = {d[CONF_SLUG] for cid, d in cams.items() if cid != editing}
            renamed = not editing or name != current.get(CONF_NAME)
            moved = user_input.get(CONF_CAMERA)
            moved = moved if editing and moved and moved != current[CONF_CAMERA] else None
            if not name_slug:
                errors[CONF_NAME] = "name_required"
            elif slug in taken or (renamed and name_slug in taken):
                errors[CONF_NAME] = "name_taken"
            elif moved and any(d.get(CONF_CAMERA) == moved for cid, d in cams.items() if cid != editing):
                errors[CONF_CAMERA] = "camera_taken"
            else:
                if moved:
                    # Another camera: its own device's sensors replace the old device's;
                    # sensors picked by hand stay, and a list changed in this save is kept.
                    old, new = suggest_camera(self.hass, current[CONF_CAMERA]), suggest_camera(self.hass, moved)
                    for key in (CONF_TRIGGERS, CONF_SKIP_WHEN):
                        picked = list(user_input.get(key) or [])
                        if picked == list(current.get(key) or []):
                            kept = [e for e in picked if e not in old[key]]
                            user_input[key] = kept + [e for e in new[key] if e not in kept]
                cams[editing or uuid4().hex] = _camera_data(
                    user_input, slug, user_input.get(CONF_CAMERA) or current[CONF_CAMERA]
                )
                return self._save({CONF_CAMERAS: cams})
        schema = _camera_schema(
            user_input or current,
            _camera_options(self.config_entry, editing),
            include_camera=bool(editing),
            subjects=_subjects(self.config_entry),
        )
        if editing:
            schema = schema.extend({vol.Required("remove", default=False): BOOL})
        return self.async_show_form(
            step_id="camera",
            data_schema=schema,
            description_placeholders={
                "camera": _camera_label(self.hass, current[CONF_CAMERA]),
                **_sensors_note(current),
            },
            errors=errors,
        )

    # --- people --------------------------------------------------------------------------

    async def async_step_people(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick a person to edit, or add one."""
        people = self._values.get(CONF_PEOPLE) or {}
        if user_input is not None:
            self._editing = None if user_input["person"] == NEW else user_input["person"]
            return await self.async_step_person()
        choices = [
            SelectOptionDict(value=pid, label=d[CONF_NAME])
            for pid, d in sorted(people.items(), key=lambda kv: kv[1][CONF_NAME].lower())
        ] + [SelectOptionDict(value=NEW, label="+ Add a person")]
        return self.async_show_form(
            step_id="people",
            data_schema=vol.Schema(
                {
                    vol.Required("person"): SelectSelector(
                        SelectSelectorConfig(options=choices, mode=SelectSelectorMode.LIST, translation_key="person_choice")
                    )
                }
            ),
        )

    async def async_step_person(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Someone who gets alerts: phone, sound, mutes, quiet zones and hours."""
        people = dict(self._values.get(CONF_PEOPLE) or {})
        editing = self._editing
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten(user_input, PERSON_SECTIONS)
            if editing and user_input.get("remove"):
                people.pop(editing)
                return self._save({CONF_PEOPLE: people})
            data = _recipient_data(user_input)
            start, end = data[CONF_QUIET_START], data[CONF_QUIET_END]
            # Saved settings are only re-checked where they changed: a phone that is gone
            # for now doesn't block editing someone's mutes.
            stored = people.get(editing) if editing else None
            notify_changed = stored is None or data[CONF_NOTIFY] != stored.get(CONF_NOTIFY)
            quiet_changed = stored is None or (start, end) != (
                stored.get(CONF_QUIET_START), stored.get(CONF_QUIET_END)
            )
            if not data[CONF_NAME]:
                errors[CONF_NAME] = "name_required"
            elif notify_changed and data[CONF_NOTIFY] and data[CONF_NOTIFY] not in _notify_services(self.hass):
                errors[CONF_NOTIFY] = "notify_unknown"
            elif quiet_changed and (bool(start) != bool(end) or (start and start == end)):
                errors["base"] = "quiet_hours_both"  # its fields sit in a folded section
            elif data[CONF_QUIET_ZONES] and not data[CONF_PERSON]:
                errors[CONF_PERSON] = "person_needed"  # quiet zones go by where their Person is
            else:
                people[editing or uuid4().hex] = data
                return self._save({CONF_PEOPLE: people})
        schema = _recipient_schema(
            self.hass, user_input or (people.get(editing) if editing else {}), _subjects(self.config_entry)
        )
        if editing:
            schema = schema.extend({vol.Required("remove", default=False): BOOL})
        return self.async_show_form(step_id="person", data_schema=schema, errors=errors)

    async def async_step_models(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten(user_input, MODELS_SECTIONS)
            errors = _validate_models(user_input)
            if not errors:
                user_input.setdefault(CONF_SECOND_OPINION, [])
                user_input.setdefault(CONF_PAID, [])
                user_input.setdefault(CONF_MAIN_START, "")
                user_input.setdefault(CONF_MAIN_END, "")
                return self._save(user_input)
        return self.async_show_form(
            step_id="models", data_schema=_models_schema(user_input or self._values), errors=errors
        )

    async def async_step_schedule(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self._save(_flatten(user_input, SCHEDULE_SECTIONS))
        return self.async_show_form(step_id="schedule", data_schema=_schedule_schema(self._values))

    async def async_step_identification(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        values = self._values
        if user_input is not None:
            # Empty = the built-in instructions, so they follow updates; only edits are stored.
            if user_input.pop("reset_instructions", False):
                user_input[CONF_INSTRUCTIONS] = ""
            text = (user_input.get(CONF_INSTRUCTIONS) or "").strip()
            if logic.is_default_instructions(text):
                text = ""
            user_input[CONF_INSTRUCTIONS] = text
            if text and any(p not in text for p in logic.REQUIRED_PLACEHOLDERS):
                errors[CONF_INSTRUCTIONS] = "missing_animals"
            else:
                user_input.setdefault(CONF_EXTRA_RULES, "")
                return self._save(user_input)
            values = {**values, **user_input}
        return self.async_show_form(
            step_id="identification",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_EXTRA_RULES, description={"suggested_value": values[CONF_EXTRA_RULES]}
                    ): LONG_TEXT,
                    vol.Required(CONF_WILDLIFE, default=values[CONF_WILDLIFE]): WILDLIFE,
                    vol.Required(CONF_REFERENCE_PHOTOS, default=values[CONF_REFERENCE_PHOTOS]): BOOL,
                    vol.Required(CONF_ABSENT_DAYS, default=values[CONF_ABSENT_DAYS]): _number(1, 365, "d"),
                    vol.Required(
                        CONF_INSTRUCTIONS, default=values[CONF_INSTRUCTIONS] or logic.DEFAULT_INSTRUCTIONS
                    ): LONG_TEXT,
                    vol.Required("reset_instructions", default=False): BOOL,
                }
            ),
            errors=errors,
            description_placeholders={
                key: "{" + key + "}"
                for key in ("animals", "location", "absent", "extra_rules", "wildlife", "unknown_kinds")
            },
        )

    async def async_step_alerts(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            user_input[CONF_REVIEW_PAGE] = (user_input.get(CONF_REVIEW_PAGE) or "").strip()
            return self._save(user_input)
        values = self._values
        return self.async_show_form(
            step_id="alerts",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ALERTS, default=values[CONF_ALERTS]): BOOL,
                    vol.Required(CONF_MIN_CONFIDENCE, default=values[CONF_MIN_CONFIDENCE]): CONFIDENCE,
                    vol.Required(CONF_EARLY_ALERT, default=values[CONF_EARLY_ALERT]): SelectSelector(
                        SelectSelectorConfig(options=EARLY_ALERT_MODES, translation_key="early_alert")
                    ),
                    vol.Required(CONF_BUTTONS, default=values[CONF_BUTTONS]): BOOL,
                    vol.Optional(
                        CONF_REVIEW_PAGE, description={"suggested_value": values.get(CONF_REVIEW_PAGE) or ""}
                    ): TEXT,
                }
            ),
        )

    async def async_step_pests(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Which kinds are pests, and where they alert."""
        if user_input is not None:
            return self._save(
                {
                    CONF_PESTS: [p.strip().title() for p in user_input.get(CONF_PESTS, []) if p.strip()],
                    **_alert_data(user_input, "pest_"),
                }
            )
        fields: dict[Any, Any] = {
            vol.Optional(CONF_PESTS, default=list(self._values.get(CONF_PESTS) or [])): PESTS,
            **_alert_fields(self._values, _camera_options(self.config_entry), "pest_"),
        }
        return self.async_show_form(step_id="pests", data_schema=vol.Schema(fields))

    async def async_step_catch_alls(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Unknown animals, other wildlife and unsure motion: where each alerts."""
        if user_input is not None:
            user_input = _flatten(user_input, CATCH_ALL_SECTIONS)
            data: dict[str, Any] = {}
            for key in CATCH_ALL_SECTIONS:
                data.update(_alert_data(user_input, f"{key}_"))
            return self._save(data)
        cameras = _camera_options(self.config_entry)
        # One folded group each, in the order the page describes them.
        fields: dict[Any, Any] = {
            vol.Required(key, default={}): _section(_alert_fields(self._values, cameras, f"{key}_"))
            for key in CATCH_ALL_SECTIONS
        }
        return self.async_show_form(step_id="catch_alls", data_schema=vol.Schema(fields))

    async def async_step_training(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input.setdefault(CONF_DATASET_DIR, "")
            folder = user_input[CONF_DATASET_DIR].strip()
            if folder and user_input.get(CONF_DATASET):
                if not Path(folder).is_absolute():
                    errors[CONF_DATASET_DIR] = "folder_not_absolute"
                elif not await self.hass.async_add_executor_job(_writable, folder):
                    errors[CONF_DATASET_DIR] = "folder_unwritable"
            if not errors:
                return self._save(user_input)
        values = {**self._values, **(user_input or {})}
        return self.async_show_form(
            errors=errors,
            step_id="training",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_DATASET, default=values[CONF_DATASET]): BOOL,
                    vol.Optional(
                        CONF_DATASET_DIR, description={"suggested_value": values[CONF_DATASET_DIR] or None}
                    ): TEXT,
                    vol.Required(CONF_DATASET_GB, default=values[CONF_DATASET_GB]): _number(1, 500, "GB"),
                    vol.Required(CONF_DATASET_FULL, default=values[CONF_DATASET_FULL]): BOOL,
                }
            ),
        )

    async def async_step_detector(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            sections = user_input
            user_input = _flatten(user_input, DETECTOR_SECTIONS)
            if "page" in sections:  # the password field left empty: no password
                user_input.setdefault(CONF_PAGE_PASSWORD, "")
            if choice := user_input.pop(CONF_DETECTOR_USE, None):
                user_input.update(_detector_use_data(choice, self._values))
            url = (user_input.get(CONF_DETECTOR_URL) or "").strip().rstrip("/")
            user_input[CONF_DETECTOR_URL] = url
            # Only a changed address is checked: saving the mode alone works while it's down.
            if url and url != self._values[CONF_DETECTOR_URL] and not await _detector_answers(self.hass, url):
                errors[CONF_DETECTOR_URL] = "detector_unreachable"
            else:
                return self._save(user_input)
        values = {**self._values, **(user_input or {})}
        return self.async_show_form(
            errors=errors,
            step_id="detector",
            description_placeholders={"example": "http://nas.local:8765"},
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_DETECTOR_URL, description={"suggested_value": values[CONF_DETECTOR_URL] or None}
                    ): TEXT,
                    vol.Required(CONF_DETECTOR_USE, default=_detector_use(values)): SelectSelector(
                        SelectSelectorConfig(options=list(DETECTOR_USES), translation_key="detector_use")
                    ),
                    vol.Required("page", default={}): _section(
                        {
                            vol.Required(CONF_PAGE_SETTINGS, default=values[CONF_PAGE_SETTINGS]): BOOL,
                            vol.Optional(
                                CONF_PAGE_PASSWORD,
                                description={"suggested_value": values[CONF_PAGE_PASSWORD] or None},
                            ): PASSWORD,
                        }
                    ),
                    vol.Required("fine_tuning", default={}): _section(
                        {
                            vol.Required(CONF_DETECTOR_MIN, default=values[CONF_DETECTOR_MIN]): NumberSelector(
                                NumberSelectorConfig(min=0.05, max=0.9, step=0.05, mode=NumberSelectorMode.BOX)
                            )
                        }
                    ),
                }
            ),
        )

    async def async_step_notifications(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            user_input.setdefault(CONF_PUBLIC_URL, "")
            return self._save(user_input)
        return self.async_show_form(
            step_id="notifications",
            description_placeholders={"example": "https://example.duckdns.org:8123"},
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_PUBLIC_URL, description={"suggested_value": self._values[CONF_PUBLIC_URL]}
                    ): TEXT
                }
            ),
        )


# --- animals (Add animal / Edit animal) -------------------------------------------------------


class AnimalSubentryFlow(ConfigSubentryFlow):
    def _reference_markdown(self, subentry_id: str) -> str:
        """The saved reference photo, shown above the form (the upload box can't show it)."""
        unique_id = f"{self._get_entry().entry_id}_{subentry_id}_reference_photo"
        entity_id = er.async_get(self.hass).async_get_entity_id("image", DOMAIN, unique_id)
        state = self.hass.states.get(entity_id) if entity_id else None
        picture = state.attributes.get("entity_picture") if state and state.state != "unavailable" else None
        if not picture:
            return "No reference photo yet."
        return "Current reference photo:\n\n" + f"![reference photo]({picture})"

    def _species(self) -> list[str]:
        return [
            s.data.get(CONF_SPECIES) or ""
            for s in self._get_entry().subentries.values()
            if s.subentry_type == SUBENTRY_ANIMAL
        ]

    def _second_opinion(self) -> bool:
        return bool(self._get_entry().options.get(CONF_SECOND_OPINION))

    def _taken(self, exclude: str | None = None) -> set[str]:
        return {
            s.data[CONF_NAME].lower()
            for s in self._get_entry().subentries.values()
            if s.subentry_type == SUBENTRY_ANIMAL and s.subentry_id != exclude
        }

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten(user_input, ANIMAL_SECTIONS)
            errors = _validate_animal(user_input, self._taken(), self._second_opinion())
            if not errors:
                name = user_input[CONF_NAME].strip()
                slug = slugify(name)
                if upload := user_input.get(CONF_REFERENCE_UPLOAD):
                    errors = await _store_upload(self.hass, upload, slug)
            if not errors:
                return self.async_create_entry(
                    title=name,
                    data=_animal_data(user_input, slug, dt_util.utcnow().isoformat()),
                    unique_id=name.lower(),
                )
        return self.async_show_form(
            step_id="user",
            data_schema=_animal_schema(
                user_input or {}, _camera_options(self._get_entry()), reconfigure=False, onboarding=False,
                species=self._species(),
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        subentry = self._get_reconfigure_subentry()
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten(user_input, ANIMAL_SECTIONS)
            errors = _validate_animal(
                user_input, self._taken(subentry.subentry_id), self._second_opinion(), subentry.data
            )
            if not errors:
                slug = subentry.data[CONF_SLUG]
                if upload := user_input.get(CONF_REFERENCE_UPLOAD):
                    errors = await _store_upload(self.hass, upload, slug)  # a new photo wins over Remove
                elif user_input.get(CONF_REMOVE_REFERENCE):
                    await self.hass.async_add_executor_job(remove_file, reference_file(self.hass, slug))
            if not errors:
                data = _animal_data(user_input, slug, subentry.data.get(CONF_ADDED) or dt_util.utcnow().isoformat())
                return self.async_update_and_abort(
                    self._get_entry(),
                    subentry,
                    title=data[CONF_NAME],
                    data=data,
                    unique_id=data[CONF_NAME].lower(),
                )
        return self.async_show_form(
            step_id="reconfigure",
            description_placeholders={"reference": self._reference_markdown(subentry.subentry_id)},
            data_schema=_animal_schema(
                user_input or subentry.data,
                _camera_options(self._get_entry()),
                reconfigure=True,
                onboarding=False,
                species=self._species(),
            ),
            errors=errors,
        )


# --- people (alerts) -------------------------------------------------------------------------


def _notify_services(hass: HomeAssistant) -> list[str]:
    return sorted(
        name
        for name in hass.services.async_services().get("notify", {})
        if name not in ("notify", "send_message", "persistent_notification")
    )


def _phone_names(hass: HomeAssistant) -> dict[str, str]:
    """Each Home Assistant app's notify service, mapped to its phone's device name."""
    dev_reg = dr.async_get(hass)
    names: dict[str, str] = {}
    for entry in hass.config_entries.async_entries("mobile_app"):
        device_name = entry.data.get("device_name") or entry.title
        if not device_name:
            continue
        devices = dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
        device = devices[0] if devices else None
        names[f"mobile_app_{slugify(device_name)}"] = (
            device and (device.name_by_user or device.name)
        ) or device_name
    return names


def _phone_person(hass: HomeAssistant, notify_service: str) -> State | None:
    """The person whose device trackers belong to the phone behind this notify service."""
    phone = phone_device(hass, notify_service, None)
    if phone is None:
        return None
    ent_reg = er.async_get(hass)
    for person in hass.states.async_all("person"):
        for tracker in person.attributes.get("device_trackers") or []:
            entry = ent_reg.async_get(tracker)
            if entry is not None and entry.device_id == phone.id:
                return person
    return None


def _recipient_schema(hass: HomeAssistant, values: Mapping[str, Any], subjects: list[str]) -> vol.Schema:
    names = _phone_names(hass)
    return vol.Schema(
        {
            vol.Required(CONF_NAME, description={"suggested_value": values.get(CONF_NAME)}): TEXT,
            vol.Optional(CONF_PERSON, description={"suggested_value": values.get(CONF_PERSON)}): PERSON,
            vol.Required(CONF_NOTIFY, description={"suggested_value": values.get(CONF_NOTIFY)}): SelectSelector(
                SelectSelectorConfig(
                    options=[SelectOptionDict(value=s, label=names.get(s, s)) for s in _notify_services(hass)],
                    custom_value=True,
                )
            ),
            vol.Required("critical_alerts", default={}): _section(
                {
                    vol.Required(CONF_MISSING_ALERTS, default=values.get(CONF_MISSING_ALERTS, True)): BOOL,
                    vol.Required(CONF_CRITICAL_SOUND, default=values.get(CONF_CRITICAL_SOUND, "default")): TEXT,
                    vol.Required(CONF_CRITICAL_VOLUME, default=values.get(CONF_CRITICAL_VOLUME, 0.7)): VOLUME,
                }
            ),
            vol.Required("mutes", default={}): _section(
                {
                    vol.Optional(
                        CONF_MUTED, default=_pick(list(values.get(CONF_MUTED) or []), subjects)
                    ): _names(subjects),
                }
            ),
            vol.Required("quiet", default={}): _section(
                {
                    vol.Optional(CONF_QUIET_ZONES, default=values.get(CONF_QUIET_ZONES, [])): ZONES,
                    vol.Optional(
                        CONF_QUIET_START, description={"suggested_value": values.get(CONF_QUIET_START)}
                    ): TIME,
                    vol.Optional(
                        CONF_QUIET_END, description={"suggested_value": values.get(CONF_QUIET_END)}
                    ): TIME,
                    vol.Required(CONF_QUIET_MODE, default=values.get(CONF_QUIET_MODE, QUIET_NORMAL)): QUIET_MODE,
                }
            ),
        }
    )


def _recipient_data(user_input: Mapping[str, Any]) -> dict[str, Any]:
    notify = str(user_input[CONF_NOTIFY]).strip().removeprefix("notify.")
    return {
        CONF_NAME: user_input[CONF_NAME].strip(),
        CONF_PERSON: user_input.get(CONF_PERSON) or None,
        CONF_NOTIFY: notify,
        CONF_QUIET_ZONES: user_input.get(CONF_QUIET_ZONES, []),
        CONF_MUTED: [n.lower() for n in user_input.get(CONF_MUTED) or []],
        CONF_QUIET_START: user_input.get(CONF_QUIET_START) or None,
        CONF_QUIET_END: user_input.get(CONF_QUIET_END) or None,
        CONF_QUIET_MODE: user_input.get(CONF_QUIET_MODE, QUIET_NORMAL),
        CONF_MISSING_ALERTS: bool(user_input.get(CONF_MISSING_ALERTS)),
        CONF_CRITICAL_SOUND: (user_input.get(CONF_CRITICAL_SOUND) or "default").strip(),
        CONF_CRITICAL_VOLUME: user_input.get(CONF_CRITICAL_VOLUME, 0.7),
    }
