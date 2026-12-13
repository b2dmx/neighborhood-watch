"""Quick on/off switches.

Each named animal: Missing mode. Each alert on the alert list: on or off for everyone who
gets it (each person's own choice is on the sidebar page's Alerts tab). Each person: their
alerts can ring through silent mode (starts on)."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import WatchConfigEntry
from .engine import RecipientConfig, WatchEngine
from .entity import WatchEntity, phone_device


async def async_setup_entry(
    hass: HomeAssistant,
    entry: WatchConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    watch = entry.runtime_data
    made: list[SwitchEntity] = []
    for subject in watch.animals.values():
        missing = MissingMode(watch, "missing_mode", animal=subject)
        made.append(missing)
        async_add_entities([missing], config_subentry_id=subject.subentry_id)
    alerts = [AlertSwitch(watch, alert) for alert in watch.alert_list]
    people = [PersonCritical(watch, person) for person in watch.recipients]  # on their phone, else the hub
    made += [*alerts, *people]
    async_add_entities([*alerts, *people])
    # Switches that are gone: a removed alert's, and the ones from before the alert list
    # (each animal's Alerts and Critical alerts, each camera's and catch-all's Critical alerts).
    wanted = {e.unique_id for e in made}
    registry = er.async_get(hass)
    for ent in er.async_entries_for_config_entry(registry, entry.entry_id):
        if ent.domain == "switch" and ent.unique_id not in wanted:
            registry.async_remove(ent.entity_id)


class MissingMode(WatchEntity, SwitchEntity):
    _attr_icon = "mdi:alert-circle-outline"

    @property
    def is_on(self) -> bool:
        return self.watch.missing_mode(self.animal)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.watch.async_set_missing_mode(self.animal, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.watch.async_set_missing_mode(self.animal, False)


class AlertSwitch(WatchEntity, SwitchEntity):
    """One alert from the alert list: on while anyone gets it. Turning it off or on does so
    for everyone it is for."""

    _attr_icon = "mdi:bell"

    def __init__(self, watch: WatchEngine, alert: Mapping[str, Any]) -> None:
        super().__init__(watch, f"alert_{alert['id']}")
        self.alert = alert
        # The dashboard card finds the alerts by this key; the name is the alert's own.
        self._attr_translation_key = "alert"
        self._attr_name = f"{watch.alert_label(alert)} alert" + (" (critical)" if alert.get("ring") else "")
        where = alert.get("where") or []
        names = {c.slug: c.name for c in watch.cameras.values()}
        self._attr_extra_state_attributes = {
            "what": watch.alert_label(alert),
            "where": "All cameras" if "*" in where else ", ".join(names.get(s, s) for s in where),
            "rings": bool(alert.get("ring")),
        }
        if alert.get("ring"):
            self._attr_icon = "mdi:bell-alert"

    def _people(self) -> list[str]:
        only = self.alert.get("only") or []
        return [p.subentry_id for p in self.watch.recipients if not only or p.subentry_id in only]

    @property
    def is_on(self) -> bool:
        people = self.watch.recipients
        return not people or any(self.watch.alert_gets(self.alert, p) for p in people)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.watch.async_set_alert(self.alert["id"], self._people(), True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.watch.async_set_alert(self.alert["id"], self._people(), False)


class PersonCritical(WatchEntity, SwitchEntity):
    """Off: this person's ringing alerts arrive as normal notifications."""

    _attr_icon = "mdi:bell-ring"

    def __init__(self, watch: WatchEngine, person: RecipientConfig) -> None:
        super().__init__(watch, "person_critical")
        self.person = person
        # Shown on the person's phone (no device of ours); the hub if no phone is found.
        if (phone := phone_device(watch.hass, person.notify, person.person)) is not None:
            self._attr_device_info = None
            self.device_entry = phone
        self._attr_translation_placeholders = {"person": person.name}
        self._attr_unique_id = f"{watch.entry.entry_id}_{person.subentry_id}_person_critical"

    @property
    def is_on(self) -> bool:
        return self.watch.person_critical_on(self.person)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.watch.async_set_critical(self.person.switch_key, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.watch.async_set_critical(self.person.switch_key, False)
