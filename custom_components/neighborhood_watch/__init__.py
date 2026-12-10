"""Neighborhood Watch: cameras → AI identification → per-animal tracking and photos."""
from __future__ import annotations

from pathlib import Path

from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv, device_registry as dr, issue_registry as ir
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration

from . import logic
from .bridge import async_setup_bridge, async_stop_bridge
from .const import CONF_CAMERA, CONF_CAMERAS, CONF_INSTRUCTIONS, CONF_SECOND_OPINION, DOMAIN, NAME
from .engine import WatchEngine
from .services import async_register_services

PLATFORMS = [Platform.AI_TASK, Platform.BINARY_SENSOR, Platform.IMAGE, Platform.SENSOR, Platform.SWITCH]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type WatchConfigEntry = ConfigEntry[WatchEngine]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    from .panel import async_register_panel  # noqa: PLC0415

    await _register_card(hass)
    await async_register_panel(hass, str((await async_get_integration(hass, DOMAIN)).version))
    from .views import ws_activity  # noqa: PLC0415

    websocket_api.async_register_command(hass, ws_activity)
    if getattr(hass, "http", None) is not None:
        from .views import FrameView  # noqa: PLC0415

        hass.http.register_view(FrameView())

    async_register_services(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: WatchConfigEntry) -> bool:
    if entry.version > 1:
        return False
    if entry.minor_version < 2:
        from .migrate import alert_rules_v2  # noqa: PLC0415

        options, changed = alert_rules_v2(
            entry.options,
            {sid: (s.subentry_type, s.data) for sid, s in entry.subentries.items()},
        )
        for sid, data in changed.items():
            hass.config_entries.async_update_subentry(entry, entry.subentries[sid], data=data)
        hass.config_entries.async_update_entry(entry, options=options, minor_version=2)
    if entry.minor_version < 3:
        from homeassistant.helpers import entity_registry as er  # noqa: PLC0415

        from .migrate import options_from_subentries_v3  # noqa: PLC0415

        options, gone = options_from_subentries_v3(
            entry.options,
            {sid: (s.subentry_type, s.data) for sid, s in entry.subentries.items()},
        )
        # Keep the cameras' and people's entities: untie them from the subentries first,
        # or removing a subentry would remove them (and their entity ids) too.
        registry = er.async_get(hass)
        for ent in er.async_entries_for_config_entry(registry, entry.entry_id):
            if ent.config_subentry_id in gone:
                registry.async_update_entity(ent.entity_id, config_subentry_id=None)
        hass.config_entries.async_update_entry(entry, options=options, minor_version=3)
        for sid in gone:
            hass.config_entries.async_remove_subentry(entry, sid)
        _drop_duplicate_camera_devices(hass, entry)
    if entry.minor_version < 4:
        # A stored copy of the built-in instructions (saved before only edits were kept)
        # is cleared, so it follows updates.
        options = dict(entry.options)
        if options.get(CONF_INSTRUCTIONS) and logic.is_default_instructions(options[CONF_INSTRUCTIONS]):
            options[CONF_INSTRUCTIONS] = ""
        hass.config_entries.async_update_entry(entry, options=options, minor_version=4)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: WatchConfigEntry) -> bool:
    watch = WatchEngine(hass, entry)
    # The hub device first: camera and animal devices hang off it.
    hub = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        name=NAME,
        manufacturer="Goobis",
        model=NAME,
        entry_type=dr.DeviceEntryType.SERVICE,
    )
    watch.hub_device_id = hub.id
    await watch.async_start()
    entry.runtime_data = watch
    async_setup_bridge(hass, entry)
    # Without a second opinion, priority animals are never confirmed and strict or recently
    # absent animals never counted: say so on the Repairs page.
    if watch.animals and not entry.options.get(CONF_SECOND_OPINION):
        ir.async_create_issue(
            hass, DOMAIN, "no_second_opinion", is_fixable=False, severity=ir.IssueSeverity.WARNING,
            translation_key="no_second_opinion",
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, "no_second_opinion")
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


def _drop_duplicate_camera_devices(hass: HomeAssistant, entry: WatchConfigEntry) -> None:
    """Before 0.11 each camera had a device of ours; its entities now live on the camera's
    own device, so ours goes."""
    from .entity import camera_device  # noqa: PLC0415

    registry = dr.async_get(hass)
    for cid, cam in (entry.options.get(CONF_CAMERAS) or {}).items():
        ours = registry.async_get_device_by_identifier((DOMAIN, f"camera_{cid}"), entry.entry_id)
        if ours is not None and camera_device(hass, cam[CONF_CAMERA]) is not None:
            registry.async_remove_device(ours.id)


async def async_unload_entry(hass: HomeAssistant, entry: WatchConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    watch = getattr(entry, "runtime_data", None)
    if unloaded and isinstance(watch, WatchEngine):
        await watch.async_stop()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: WatchConfigEntry) -> None:
    async_stop_bridge(hass, entry.entry_id)


async def _async_reload(hass: HomeAssistant, entry: WatchConfigEntry) -> None:
    watch = getattr(entry, "runtime_data", None)
    if isinstance(watch, WatchEngine) and watch.own_updates:
        # A note added by the add_note action: already in effect, nothing to reload.
        watch.own_updates -= 1
        return
    await hass.config_entries.async_reload(entry.entry_id)


CARD_URL = f"/{DOMAIN}/neighborhood-watch-card.js"
# The card and the files it loads from beside it (the pixel-art animals among them).
CARD_FILES = (
    "neighborhood-watch-card.js",
    "neighborhood-watch-card-shared.js",
    "neighborhood-watch-card-style.js",
    "neighborhood-watch-card-photo.js",
    "neighborhood-watch-card-review.js",
    "neighborhood-watch-card-sections.js",
    "neighborhood-watch-sprites.js",
)


async def _register_card(hass: HomeAssistant) -> None:
    """Serve the dashboard card and load it on every dashboard (no resource to add)."""
    if getattr(hass, "http", None) is None:
        return
    from homeassistant.components.http import StaticPathConfig  # noqa: PLC0415

    folder = Path(__file__).parent / "frontend"
    # No long-lived cache: browsers revalidate, so a card update shows without a restart.
    await hass.http.async_register_static_paths(
        [StaticPathConfig(f"/{DOMAIN}/{name}", str(folder / name), False) for name in CARD_FILES]
    )
    if "frontend" in hass.config.components:
        from homeassistant.components.frontend import add_extra_js_url  # noqa: PLC0415

        integration = await async_get_integration(hass, DOMAIN)
        add_extra_js_url(hass, f"{CARD_URL}?v={integration.version}")

