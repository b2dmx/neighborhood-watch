"""Alerts in a real Home Assistant: the alert list (made from older settings here), who
gets each one, ringing, visits, per-person mutes and quiet hours, and missing mode."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.components.camera import Image
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.setup import async_setup_component

from custom_components.neighborhood_watch.const import DOMAIN

from .test_ha_integration import FIRST, NIGHT, SECOND, FakeAI, animal_sub, camera_sub, trigger
from .helpers import _jpeg, add_alert, person_sub

EVERY = ["*"]


@pytest.fixture
async def watch(hass: HomeAssistant, tmp_path: Path, freezer):
    freezer.move_to(NIGHT)  # 22:00 local
    hass.config.config_dir = str(tmp_path)
    hass.config.media_dirs = {"local": str(tmp_path / "media")}
    hass.config.external_url = "https://example.ui.nabu.casa"
    assert await async_setup_component(hass, "homeassistant", {})
    for model in (FIRST, SECOND):
        hass.states.async_set(model, "unknown")
    for slug in ("garage", "yard"):
        hass.states.async_set(f"binary_sensor.{slug}_motion", "off")
        hass.states.async_set(f"binary_sensor.{slug}_person", "off")
    hass.states.async_set("person.ann", "Work")
    hass.states.async_set("zone.work", "0", {"friendly_name": "Work"})
    for name in ("bo", "cy", "dee"):
        hass.states.async_set(f"person.{name}", "home")

    sent: list[dict[str, Any]] = []
    for name in ("ann", "bo", "cy", "dee"):

        async def phone(call: ServiceCall, who: str = name) -> None:
            sent.append({"to": who, **call.data})

        hass.services.async_register("notify", f"mobile_app_{name}", phone)

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Neighborhood Watch",
        minor_version=2,
        options={
            "first_look": [FIRST],
            "second_opinion": [SECOND],
            "paid_models": [],
            "use_dark": False,
            "unknown_alert_at": EVERY,
            "other_alert_at": ["garage"],
            "motion_alert_at": [],
            "pests": ["Raccoon", "Opossum"],
            "pest_alert_at": EVERY,
            "pest_critical_at": ["garage"],
        },
        subentries_data=[
            camera_sub("Garage", "garage", "binary_sensor.garage_motion", critical_except=["luna"]),
            camera_sub("Yard", "yard", "binary_sensor.yard_motion"),
            animal_sub("Luna", priority=True, pattern="blotchy", base="white", known_last_seen=None,
                       alert_at=EVERY, critical_at=[]),
            animal_sub("Milo", alert_at=EVERY, critical_at=[]),
            person_sub("Ann", missing_alerts=True, quiet_zones=["zone.work"]),
            person_sub("Bo"),
            person_sub("Cy", missing_alerts=True, quiet_start="21:00:00", quiet_end="07:00:00", quiet_mode="none"),
            person_sub("Dee", muted=["raccoon"]),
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
        yield {"entry": entry, "ai": ai, "sent": sent}


def to(sent: list[dict[str, Any]], who: str) -> list[dict[str, Any]]:
    return [m for m in sent if m["to"] == who]


def level(msg: dict[str, Any]) -> str:
    return msg["data"]["push"]["interruption-level"]


async def switch(hass: HomeAssistant, entity_id: str, on: bool) -> None:
    await hass.services.async_call("switch", "turn_on" if on else "turn_off", {"entity_id": entity_id}, blocking=True)


async def later(freezer, minutes: float) -> None:
    freezer.tick(timedelta(minutes=minutes))


def person(watch, name: str) -> str:
    return next(r.subentry_id for r in watch["entry"].runtime_data.recipients if r.name == name)


GARAGE_RINGS = {"what": ["*"], "where": ["garage"], "ring": True, "sure": "low", "except": ["luna"]}


async def test_older_settings_become_the_alert_list(hass, watch):
    w = watch["entry"].runtime_data
    rows = [(w.alert_label(a), a["where"], a["ring"], a["every"], bool(w.alert_off.get(a["id"]))) for a in w.alert_list]
    assert rows == [
        ("Any named animal", ["*"], False, False, False),  # both animals alerted everywhere
        ("Pests", ["*"], False, True, False),
        ("Pests", ["garage"], True, True, True),  # its critical switch was off: off for everyone
        ("Unknown animals", ["*"], False, False, False),
        ("Other wildlife", ["garage"], False, False, False),
    ]  # unsure motion alerted nowhere: no alert
    before = [a["id"] for a in w.alert_list]
    assert await hass.config_entries.async_reload(watch["entry"].entry_id)
    await hass.async_block_till_done()
    assert [a["id"] for a in watch["entry"].runtime_data.alert_list] == before  # converted once


async def test_switches_exist_where_they_should(hass, watch):
    for entity_id in ("switch.luna_missing_mode", "switch.milo_missing_mode", "switch.neighborhood_watch_any_named_animal_alert",
                      "switch.neighborhood_watch_pests_alert"):
        assert hass.states.get(entity_id) is not None, entity_id
    assert hass.states.get("switch.neighborhood_watch_any_named_animal_alert").state == "on"
    assert hass.states.get("switch.neighborhood_watch_pests_alert_critical").state == "off"
    # The switches from before the alert list are gone.
    for entity_id in ("switch.luna_alerts", "switch.milo_critical_alerts", "switch.raccoon_alerts",
                      "switch.garage_critical_alerts_for_anything_here", "switch.neighborhood_watch_pests_critical_alerts"):
        assert hass.states.get(entity_id) is None, entity_id


async def test_a_ringing_alert_critical_only_at_its_cameras(hass, watch, freezer):
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    await trigger(hass, "garage")
    assert level(to(watch["sent"], "bo")[-1]) == "active"  # the ringing one is off: a normal alert
    await later(freezer, 4)
    await switch(hass, "switch.neighborhood_watch_pests_alert_critical", True)
    watch["ai"].say(FIRST, "Raccoon|high|na|na|", "Raccoon|high|na|na|")
    await trigger(hass, "yard")
    assert level(to(watch["sent"], "bo")[-1]) == "active"  # not one of its cameras
    await later(freezer, 4)
    await trigger(hass, "garage")
    assert level(to(watch["sent"], "bo")[-1]) == "critical"
    assert level(to(watch["sent"], "ann")[-1]) == "active"  # at work: toned down
    assert len(to(watch["sent"], "bo")) == 3  # two alerts cover it: still one notification each time


async def test_anything_at_a_camera_rings_except_who_is_left_out(hass, watch, freezer):
    await add_alert(hass, watch, **GARAGE_RINGS)
    watch["ai"].say(FIRST, "Milo|high|na|na|", "Luna|high|blotchy|white|")
    watch["ai"].say(SECOND, "Luna|high|blotchy|white|")
    await trigger(hass, "garage")
    (milo,) = to(watch["sent"], "bo")
    assert (milo["title"], level(milo)) == ("Possible Milo — Garage", "critical")
    await later(freezer, 4)
    await trigger(hass, "garage")
    luna = to(watch["sent"], "bo")[-1]
    assert (luna["title"], level(luna)) == ("Possible Luna — Garage", "active")


async def test_same_visit_updates_quietly_but_pests_alert_again(hass, watch, freezer):
    watch["ai"].say(FIRST, "Milo|high|na|na|", "Milo|high|na|na|", "Milo|high|na|na|")
    await trigger(hass, "yard")
    await later(freezer, 5)
    await trigger(hass, "yard")
    await later(freezer, 20)  # longer than the cooldown (3) + 10: a new visit
    await trigger(hass, "yard")
    first, again, new_visit = to(watch["sent"], "bo")
    assert level(first) == "active" and level(new_visit) == "active"
    assert level(again) == "passive" and again["data"]["alert_once"] is True
    assert first["data"]["tag"] == again["data"]["tag"] == "yard_milo"

    watch["sent"].clear()
    watch["ai"].say(FIRST, "Raccoon|high|na|na|", "Raccoon|high|na|na|")
    await later(freezer, 4)
    await trigger(hass, "yard")
    await later(freezer, 4)
    await trigger(hass, "yard")
    assert [level(m) for m in to(watch["sent"], "bo")] == ["active", "active"]


async def test_an_alert_switched_off_but_another_still_covers_it(hass, watch, freezer):
    await switch(hass, "switch.neighborhood_watch_any_named_animal_alert", False)
    watch["ai"].say(FIRST, "Milo|high|na|na|", "Milo|high|na|na|")
    await trigger(hass, "yard")
    assert watch["sent"] == []
    await add_alert(hass, watch, **GARAGE_RINGS)
    assert hass.states.get("switch.neighborhood_watch_any_named_animal_alert").state == "off"  # kept over the reload
    await trigger(hass, "garage")
    assert level(to(watch["sent"], "bo")[-1]) == "critical"


async def test_one_person_switches_an_alert_off_for_themselves(hass, watch):
    w = watch["entry"].runtime_data
    pets = next(a for a in w.alert_list if a["what"] == ["pets"])
    await w.async_set_alert(pets["id"], [person(watch, "Bo")], False)
    assert hass.states.get("switch.neighborhood_watch_any_named_animal_alert").state == "on"  # Dee and Ann still get it
    watch["ai"].say(FIRST, "Milo|high|na|na|")
    await trigger(hass, "yard")
    assert to(watch["sent"], "bo") == [] and len(to(watch["sent"], "dee")) == 1


async def test_an_alert_only_for_one_person(hass, watch):
    made = await add_alert(hass, watch, what=["species:cat"], where=["yard"], ring=True, only=[person(watch, "Dee")])
    w = watch["entry"].runtime_data
    assert w.alert_label(made) == "Any cat"
    watch["ai"].say(FIRST, "Milo|high|na|na|")
    await trigger(hass, "yard")
    assert level(to(watch["sent"], "dee")[-1]) == "critical"
    assert level(to(watch["sent"], "bo")[-1]) == "active"  # Bo has only the Any pet one
    # Its switch is Dee's alone: off, and she is back to the normal one.
    await switch(hass, "switch.neighborhood_watch_any_cat_alert_critical", False)
    assert w.alert_off[made["id"]] == [person(watch, "Dee")]


async def test_muted_and_quiet_hours_per_person(hass, watch):
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    await trigger(hass, "yard")
    assert sorted({m["to"] for m in watch["sent"]}) == ["ann", "bo"]  # Dee muted it; Cy is in quiet hours


async def test_missing_mode_for_any_animal_asks_twice_and_always_arrives(hass, watch):
    await switch(hass, "switch.milo_missing_mode", True)
    hass.states.async_set("person.ann", "home")
    watch["ai"].say(FIRST, "Milo|low|na|na|")
    watch["ai"].say(SECOND, "Milo|low|na|na|")
    await trigger(hass, "yard")
    assert SECOND in watch["ai"].calls  # a missing animal always gets a second look
    (ann,) = to(watch["sent"], "ann")
    assert (ann["title"], level(ann), ann["data"]["push"]["sound"]["volume"]) == ("Missing: possible Milo — Yard", "critical", 1.0)
    (cy,) = to(watch["sent"], "cy")
    assert level(cy) == "active"  # quiet hours with "no alerts" still let missing mode through
    assert to(watch["sent"], "bo") == []  # a low guess at a cat that isn't missing for Bo


async def test_catch_alls(hass, watch, freezer):
    watch["ai"].say(FIRST, "None|low|na|na|", "Fox|high|na|na|", "Fox|high|na|na|", "Unknown Cat|medium|uniform|black|small black cat")
    watch["ai"].say(SECOND, "None|low|na|na|", "Unknown Cat|medium|uniform|black|small black cat")
    await trigger(hass, "garage")
    assert watch["sent"] == []  # unsure motion alerts nowhere here
    await trigger(hass, "yard")
    assert watch["sent"] == []  # other wildlife only at the garage
    await later(freezer, 4)
    await trigger(hass, "garage")
    assert {m["title"] for m in watch["sent"]} == {"Possible Fox — Garage"}
    watch["sent"].clear()
    await later(freezer, 4)
    await trigger(hass, "yard")
    assert {m["title"] for m in watch["sent"]} == {"Possible Unknown Cat — Yard"}


async def test_person_switch_turns_their_ringing_alerts_normal(hass, watch):
    await switch(hass, "switch.neighborhood_watch_bo_gets_critical_alerts", False)
    await add_alert(hass, watch, **GARAGE_RINGS)
    watch["ai"].say(FIRST, "Milo|high|na|na|")
    await trigger(hass, "garage")
    assert level(to(watch["sent"], "bo")[-1]) == "active"
    assert level(to(watch["sent"], "dee")[-1]) == "critical"


async def test_pests_and_wildlife_without_pages(hass, watch, freezer):
    watch["ai"].say(FIRST, "Opossum|high|na|na|", "Opossum|high|na|na|", "Opossum|high|na|na|", "Groundhog|high|na|na|")
    await trigger(hass, "garage")
    await later(freezer, 4)
    await trigger(hass, "garage")
    assert [m["title"] for m in to(watch["sent"], "bo")] == ["Pest: possible Opossum — Garage", "Pest: possible Opossum — Garage"]
    assert [level(m) for m in to(watch["sent"], "bo")] == ["active", "active"]  # a pest alerts every time
    assert hass.states.get("binary_sensor.neighborhood_watch_pest_on_camera").state == "on"
    assert hass.states.get("binary_sensor.neighborhood_watch_pest_on_camera").attributes["camera"] == "Garage"
    await later(freezer, 4)
    await trigger(hass, "yard")
    await later(freezer, 4)
    await trigger(hass, "yard")
    wildlife = hass.states.get("sensor.neighborhood_watch_wildlife")
    kinds = wildlife.attributes["kinds"]
    assert wildlife.state == "Groundhog · Yard"
    assert kinds["Opossum"]["pest"] is True and kinds["Opossum"]["tonight"] == 3
    assert kinds["Groundhog"]["pest"] is False
    assert len(to(watch["sent"], "bo")) == 3  # the opossum at the yard too; a groundhog never alerts
    assert hass.states.get("sensor.opossum_last_seen") is None


async def test_any_of_a_persons_quiet_hours_counts(hass, watch, freezer):
    w = watch["entry"].runtime_data
    quiet = {"quiet_times": [["01:00:00", "02:00:00"], ["21:30:00", "22:30:00"]], "quiet_mode": "none"}
    w.async_update_person(person(watch, "Bo"), quiet)  # it is 22:00: inside the second window
    watch["ai"].say(FIRST, "Milo|high|na|na|", "Milo|high|na|na|")
    await trigger(hass, "yard")
    assert to(watch["sent"], "bo") == [] and len(to(watch["sent"], "dee")) == 1
    await later(freezer, 45)  # 22:45: outside both
    await trigger(hass, "yard")
    assert len(to(watch["sent"], "bo")) == 1


async def test_an_alert_only_at_its_times_and_days(hass, watch, freezer):
    from homeassistant.util import dt as dt_util

    await switch(hass, "switch.neighborhood_watch_any_named_animal_alert", False)
    today = dt_util.now().weekday()  # it is 22:00
    await add_alert(hass, watch, what=["animal:milo"], where=["*"], start="21:00", end="22:30", days=[today])
    await add_alert(hass, watch, what=["animal:milo"], where=["*"], ring=True, days=[(today + 1) % 7])
    watch["ai"].say(FIRST, "Milo|high|na|na|", "Milo|high|na|na|")
    await trigger(hass, "yard")
    assert [level(m) for m in to(watch["sent"], "bo")] == ["active"]  # the ringing one is for tomorrow
    await later(freezer, 45)  # 22:45: past its window
    await trigger(hass, "yard")
    assert len(to(watch["sent"], "bo")) == 1


async def test_quiet_hours_on_some_days_only(hass, watch, freezer):
    from homeassistant.util import dt as dt_util

    w = watch["entry"].runtime_data
    today = dt_util.now().weekday()
    w.async_update_person(person(watch, "Bo"), {"quiet_times": [["21:00:00", "23:00:00", [(today + 1) % 7]]], "quiet_mode": "none"})
    w.async_update_person(person(watch, "Dee"), {"quiet_times": [["21:00:00", "23:00:00", [today]]], "quiet_mode": "none"})
    watch["ai"].say(FIRST, "Milo|high|na|na|")
    await trigger(hass, "yard")
    assert len(to(watch["sent"], "bo")) == 1 and to(watch["sent"], "dee") == []
