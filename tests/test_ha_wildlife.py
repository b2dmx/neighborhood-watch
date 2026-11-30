"""Wildlife and pests, who hears about them, and scaring them off."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from pytest_homeassistant_custom_component.common import async_fire_time_changed
from homeassistant.core import ServiceCall
from homeassistant.util import dt as dt_util

from custom_components.neighborhood_watch.const import DOMAIN
from .test_ha_integration import FIRST, SECOND, trigger
from .helpers import camera_options, kinds, state, watch  # noqa: F401 - watch is a fixture


async def test_wildlife_is_tracked_on_the_hub(hass, watch):
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    await trigger(hass, "yard")
    raccoon = kinds(hass)["Raccoon"]
    assert (raccoon["where"], raccoon["tonight"], raccoon["pest"]) == ("Yard", 1, True)
    pest = state(hass, "binary_sensor.neighborhood_watch_pest_on_camera")
    assert (pest.state, pest.attributes["animal"], pest.attributes["camera"]) == ("on", "Raccoon", "Yard")
    assert state(hass, "switch.neighborhood_watch_pests_critical_alerts").state == "off"
    assert hass.states.get("sensor.raccoon_location") is None  # no device per wild animal
    assert state(hass, "switch.garage_critical_alerts_for_anything_here").state == "off"
    (event,) = watch["events"]
    assert event.data["sighting_id"]


async def test_older_setup_is_moved_to_alert_at(hass, watch):
    """0.6 settings become today's: house cameras and alert scopes → Alert at, cameras and
    people → Configure, wildlife pages → the pest list."""
    entry = watch["entry"]
    assert entry.minor_version == 4
    assert sorted(s.subentry_type for s in entry.subentries.values()) == ["animal", "animal"]
    opts = entry.options
    garage, yard = camera_options(entry, "Garage"), camera_options(entry, "Yard")
    assert garage["critical_except"] == ["luna"] and "house" not in garage
    assert yard["critical_except"] == ["luna"]
    assert sorted(p["name"] for p in opts["people"].values()) == ["Ann", "Bo"]
    assert opts["pests"] == ["Raccoon"]  # the opossum wasn't a pest: it's other wildlife now
    milo = next(s.data for s in entry.subentries.values() if s.title == "Milo")
    assert milo["alert_at"] == ["*"] and milo["critical_at"] == []
    assert opts["unknown_alert_at"] == ["*"] and "unknown_alerts" not in opts
    assert opts["other_alert_at"] == ["garage"] and opts["motion_alert_at"] == ["garage"]
    assert "mode" not in opts


async def test_critical_switch_but_quiet_zone_mutes_it(hass, watch):
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.neighborhood_watch_pests_critical_alerts"}, blocking=True)
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    await trigger(hass, "yard")
    by = {m["to"]: m["data"]["push"] for m in watch["sent"]}
    assert by["bo"]["interruption-level"] == "critical"
    assert by["bo"]["sound"] == {"name": "chime.wav", "critical": 1, "volume": 0.7}
    assert by["ann"]["interruption-level"] == "active"  # Ann is at work


async def test_missing_mode_goes_to_missing_people_only(hass, watch):
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.luna_missing_mode"}, blocking=True)
    hass.states.async_set("person.ann", "home")
    watch["ai"].say(FIRST, "Luna|low|blotchy|white|")
    watch["ai"].say(SECOND, "Luna|low|blotchy|white|")
    await trigger(hass, "yard")
    (msg,) = watch["sent"]
    assert msg["to"] == "ann"
    assert msg["title"] == "Missing: possible Luna — Yard"
    assert msg["data"]["push"]["sound"]["volume"] == 1.0


async def test_opossum_only_where_chosen(hass, watch, freezer):
    watch["ai"].say(FIRST, "Opossum|high|na|na|", "Opossum|high|na|na|")
    await trigger(hass, "yard")
    assert watch["sent"] == []
    await trigger(hass, "garage")
    assert {m["title"] for m in watch["sent"]} == {"Possible Opossum — Garage"}


async def test_alerts_off(hass, watch):
    entry = watch["entry"]
    hass.config_entries.async_update_entry(entry, options={**entry.options, "alerts": False})
    await hass.async_block_till_done()
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    await trigger(hass, "yard")
    assert watch["sent"] == []


async def test_pest_turns_on_lights_that_were_off_then_back_off(hass, watch, freezer):
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    await trigger(hass, "garage")
    assert watch["on"][0].data["entity_id"] == ["light.garage_flood", "light.porch"]
    msg = watch["sent"][0]
    assert msg["title"] == "Pest: possible Raccoon — Garage"
    assert msg["message"].endswith("· Lights on")
    freezer.tick(timedelta(minutes=3))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    (off,) = watch["off"]
    assert off.data["entity_id"] == ["light.garage_flood"]  # the porch was already on


async def test_night_summary_counts_wildlife(hass, watch):
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    await trigger(hass, "yard")
    result = await hass.services.async_call(DOMAIN, "build_summary", {}, blocking=True, return_response=True)
    assert result["lines"] == ["Raccoon — 1 sighting (Yard)"]


async def test_wildlife_names_and_notes_reach_the_prompt(hass, watch):
    w = watch["watch"]
    prompt, _ = w._prompt(w.cameras["yard"])
    assert "Listed wildlife (name these by kind): Raccoon, Squirrel, Chipmunk, Opossum" in prompt  # pests first


async def test_android_critical_fields_and_plain_notify(hass, watch):
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.neighborhood_watch_pests_critical_alerts"}, blocking=True)
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    await trigger(hass, "yard")
    bo = next(m for m in watch["sent"] if m["to"] == "bo")
    assert (bo["data"]["ttl"], bo["data"]["priority"], bo["data"]["channel"]) == (0, "high", "alarm_stream")


async def test_a_plain_notify_service_gets_the_picture_link_in_the_text(hass, watch):
    from dataclasses import replace

    from custom_components.neighborhood_watch import logic

    w = watch["watch"]
    chat: list[dict[str, Any]] = []

    async def family_chat(call: ServiceCall) -> None:
        chat.append(dict(call.data))

    hass.services.async_register("notify", "family_chat", family_chat)
    alert = logic.Alert("animal", "Milo", "Milo is in the yard.", "milo", logic.NORMAL)
    image = w.image_url("yard", dt_util.utcnow())
    bo = next(p for p in w.recipients if p.name == "Bo")
    await w._send(replace(bo, notify="family_chat"), alert, image, [])
    assert chat == [{"title": "Milo", "message": f"Milo is in the yard.\n{image}"}]
    await w._send(bo, alert, image, [])
    phone = watch["sent"][-1]
    assert phone["message"] == "Milo is in the yard." and phone["data"]["image"] == image


async def test_low_wildlife_counts_as_possible(hass, watch, freezer):
    watch["ai"].say(FIRST, "Raccoon|low|na|na|", "Raccoon|high|na|na|")
    watch["ai"].say(SECOND, "Raccoon|low|na|na|")
    await trigger(hass, "yard")
    freezer.tick(timedelta(minutes=4))
    await trigger(hass, "yard")
    result = await hass.services.async_call(DOMAIN, "build_summary", {}, blocking=True, return_response=True)
    assert result["lines"] == ["Raccoon — 2 sightings (1 confirmed, 1 possible) (Yard)"]


async def test_reload_turns_the_deterrent_lights_off(hass, watch):
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    await trigger(hass, "garage")
    assert watch["on"] and not watch["off"]
    assert await hass.config_entries.async_reload(watch["entry"].entry_id)
    await hass.async_block_till_done()
    (off,) = watch["off"]
    assert off.data["entity_id"] == ["light.garage_flood"]
    assert "deterring" not in watch["entry"].runtime_data.data


async def test_lights_left_on_before_a_restart_go_off(hass, watch, hass_storage):
    entry = watch["entry"]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["deterring"] = {"garage": ["light.garage_flood"]}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    (off,) = watch["off"]
    assert off.data["entity_id"] == ["light.garage_flood"]


async def test_alerts_go_out_after_the_check_lock_is_released(hass, watch):
    w = watch["watch"]
    held: list[bool] = []

    async def phone(call: ServiceCall) -> None:
        held.append(w._lock.locked())

    hass.services.async_register("notify", "mobile_app_bo", phone)
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    await hass.services.async_call(DOMAIN, "identify", {"camera": "yard"}, blocking=True, return_response=True)
    assert held and not any(held)  # sent by the time identify returns, without the lock


async def test_a_pest_from_the_first_look_gets_a_free_second_opinion(hass, watch):
    # A cat called a raccoon would send a wrong pest alert: wildlife that alerts is checked.
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    watch["ai"].say(SECOND, "Milo|high|na|na|")
    await trigger(hass, "yard")
    assert watch["ai"].calls == [FIRST, SECOND]
    # A harmless kind (a deer) isn't.
    watch["ai"].calls.clear()
    watch["ai"].say(FIRST, "Deer|high|na|na|")
    await trigger(hass, "garage")
    assert watch["ai"].calls == [FIRST]
