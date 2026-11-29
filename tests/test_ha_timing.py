"""When checks run, the AI chain's limits, prompts and notes."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch
import pytest

from pytest_homeassistant_custom_component.common import async_fire_time_changed
from homeassistant.core import ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.neighborhood_watch.const import DOMAIN
from .test_ha_integration import FIRST, SECOND, trigger
from .helpers import _with_naming_detector, camera_options, watch  # noqa: F401 - watch is a fixture


async def test_timed_checks_for_cameras_without_sensors(hass, watch, freezer):
    entry = watch["entry"]
    cameras = {cid: ({**d, "check_every": 5} if d["name"] == "Yard" else d) for cid, d in entry.options["cameras"].items()}
    hass.config_entries.async_update_entry(entry, options={**entry.options, "cameras": cameras})
    await hass.async_block_till_done()
    watch["ai"].say(FIRST, "None|high|na|na|")
    freezer.tick(timedelta(minutes=5, seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert watch["ai"].calls == [FIRST]


async def test_watch_all_day(hass, watch, freezer):
    from datetime import datetime


    entry = watch["entry"]
    hass.config_entries.async_update_entry(entry, options={**entry.options, "watch_always": True})
    await hass.async_block_till_done()
    freezer.move_to(datetime(2026, 10, 14, 19, 0, tzinfo=dt_util.UTC))  # noon Pacific
    watch["ai"].say(FIRST, "None|high|na|na|")
    await trigger(hass, "yard")
    assert watch["ai"].calls == [FIRST]


async def test_camera_notes_reach_only_that_camera(hass, watch):
    w = watch["watch"]
    garage, _ = w._prompt(w.cameras["garage"])
    yard, _ = w._prompt(w.cameras["yard"])
    assert "ABOUT THIS CAMERA'S VIEW: The bins are at the left edge." in garage
    assert "bins" not in yard


async def test_add_note_goes_where_the_ai_uses_it(hass, watch):
    entry = watch["entry"]
    before = entry.runtime_data
    result = await hass.services.async_call(
        DOMAIN, "add_note", {"camera": "Yard", "note": "The dark shape by the fence is a bush."},
        blocking=True, return_response=True,
    )
    assert result == {"added_to": "Yard"}
    await hass.async_block_till_done()  # let the update listener run
    await hass.services.async_call(
        DOMAIN, "add_note", {"animal": "milo", "note": "Looks very bright under strong infrared."},
        blocking=True, return_response=True,
    )
    await hass.async_block_till_done()
    data = {s.title: s.data for s in entry.subentries.values()}
    assert camera_options(entry, "Yard")["ai_notes"] == "The dark shape by the fence is a bush."
    assert data["Milo"]["tips"].endswith("Looks very bright under strong infrared.")
    w = entry.runtime_data
    assert w is before and w.own_updates == 0  # saved without a reload
    prompt, _ = w._prompt(w.cameras["yard"])
    assert "bush" in prompt and "very bright under strong infrared" in prompt
    # A later settings change still reloads.
    hass.config_entries.async_update_entry(entry, options={**entry.options, "alerts": False})
    await hass.async_block_till_done()
    assert entry.runtime_data is not before
    prompt, _ = entry.runtime_data._prompt(entry.runtime_data.cameras["yard"])
    assert "bush" in prompt

    from homeassistant.exceptions import ServiceValidationError

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "add_note", {"animal": "Dragon", "note": "x"}, blocking=True, return_response=True)


async def test_a_slow_ai_does_not_hold_up_other_cameras(hass, watch):
    w = watch["watch"]
    release = asyncio.Event()
    asked: list[str] = []

    async def slow_ai(call: ServiceCall) -> dict[str, Any]:
        asked.append(call.data["entity_id"])
        await release.wait()
        return {"conversation_id": "x", "data": "Milo|high|na|na|"}

    hass.services.async_register("ai_task", "generate_data", slow_ai, supports_response=SupportsResponse.ONLY)

    async def until(condition) -> None:
        # Waits in real time (a thread's sleep), since the test loop's clock may not move.
        for _ in range(500):
            if condition():
                return
            await hass.async_add_executor_job(time.sleep, 0.01)
        raise AssertionError("timed out")

    hass.states.async_set("binary_sensor.garage_motion", "on")
    await until(lambda: asked)  # the garage's AI is thinking
    assert "yard" not in w.frames
    hass.states.async_set("binary_sensor.yard_motion", "on")
    await until(lambda: "yard" in w.frames)  # the yard's snapshot didn't wait for it
    await until(lambda: len(asked) == 2)  # and its AI is asked without waiting either
    release.set()
    await hass.async_block_till_done()
    assert len(asked) == 2
    assert {s["camera"] for s in w.sightings()} == {"garage", "yard"}


async def test_the_ai_chain_has_a_total_time_cap(hass, watch):
    from custom_components.neighborhood_watch import engine

    async def never(call: ServiceCall) -> dict[str, Any]:
        await asyncio.Event().wait()
        return {}

    hass.services.async_register("ai_task", "generate_data", never, supports_response=SupportsResponse.ONLY)
    with patch.object(engine.ai, "IDENTIFY_CAP_SECONDS", 0):  # the test clock is frozen
        result = await hass.services.async_call(DOMAIN, "identify", {"camera": "yard"}, blocking=True, return_response=True)
    assert result["models_used"] == "none answered" and result["animal"] == "No answer"
    assert watch["watch"].camera_state("yard")["last"]["models_used"] == "none answered"


async def test_at_the_time_cap_what_the_ai_had_said_still_counts(hass, watch):
    from custom_components.neighborhood_watch import engine

    real_timeout = asyncio.timeout
    caps: list[asyncio.Timeout] = []

    def timeout(delay):
        if delay != 12345:
            return real_timeout(delay)
        caps.append(real_timeout(None))
        return caps[-1]

    async def answer(call: ServiceCall) -> dict[str, Any]:
        model = call.data["entity_id"]
        if model == "ai_task.down":
            raise HomeAssistantError("down")
        if model == FIRST:
            return {"conversation_id": "x", "data": "Milo|high|na|na|"}
        caps[-1].reschedule(asyncio.get_running_loop().time())  # the cap runs out now
        await asyncio.Event().wait()
        return {}

    hass.services.async_register("ai_task", "generate_data", answer, supports_response=SupportsResponse.ONLY)
    watch["watch"].options["first_look"] = ["ai_task.down", FIRST]  # Milo from a backup
    with patch.object(engine.ai, "IDENTIFY_CAP_SECONDS", 12345), patch.object(engine.ai.asyncio, "timeout", timeout):
        result = await hass.services.async_call(DOMAIN, "identify", {"camera": "yard"}, blocking=True, return_response=True)
    # The second opinion never came: the backup's Milo stands, capped at medium.
    assert result["animal"] == "Milo" and result["confidence"] == "medium"
    assert result["models_used"] == watch["watch"].data["ai"]["last_models"] != "none answered"
    assert "+" not in result["models_used"]


async def test_the_cap_during_a_priority_second_opinion_keeps_the_first_answer(hass, watch):
    from custom_components.neighborhood_watch import engine

    real_timeout = asyncio.timeout
    caps: list[asyncio.Timeout] = []

    def timeout(delay):
        if delay != 12345:
            return real_timeout(delay)
        caps.append(real_timeout(None))
        return caps[-1]

    async def answer(call: ServiceCall) -> dict[str, Any]:
        if call.data["entity_id"] == FIRST:
            return {"conversation_id": "x", "data": "Luna|high|blotchy|white|"}
        caps[-1].reschedule(asyncio.get_running_loop().time())  # the cap runs out now
        await asyncio.Event().wait()
        return {}

    hass.services.async_register("ai_task", "generate_data", answer, supports_response=SupportsResponse.ONLY)
    w = watch["watch"]
    with patch.object(engine.ai, "IDENTIFY_CAP_SECONDS", 12345), patch.object(engine.ai.asyncio, "timeout", timeout):
        result = await hass.services.async_call(DOMAIN, "identify", {"camera": "yard"}, blocking=True, return_response=True)
    # The priority double-check never finished: the main model's Luna stands, at medium.
    assert result["animal"] == "Luna" and result["confidence"] == "medium"
    assert "+" not in result["models_used"] and result["models_used"] != "none answered"
    second = w.data["ai"]["models"][SECOND]
    assert second["errors"] == 1 and second["last_error"] == "Cut off by the time limit"


async def test_add_note_rejects_a_blank_note_and_skips_a_repeat(hass, watch):
    import voluptuous as vol

    entry = watch["entry"]
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN, "add_note", {"camera": "Yard", "note": "   "}, blocking=True, return_response=True
        )
    for note in ("The bins are by the gate.", "  the bins are by the gate. "):
        result = await hass.services.async_call(
            DOMAIN, "add_note", {"camera": "Yard", "note": note}, blocking=True, return_response=True
        )
        assert result == {"added_to": "Yard"}
        await hass.async_block_till_done()
    assert camera_options(entry, "Yard")["ai_notes"] == "The bins are by the gate."
    tip = "Has a short tail."
    for _ in range(2):
        result = await hass.services.async_call(
            DOMAIN, "add_note", {"animal": "Milo", "note": tip}, blocking=True, return_response=True
        )
        assert result == {"added_to": "Milo"}
        await hass.async_block_till_done()
    tips = next(s.data for s in entry.subentries.values() if s.title == "Milo")["tips"]
    assert tips.count(tip) == 1


async def test_sighting_windows_stop_at_their_cutoff(hass, watch):
    w = watch["entry"].runtime_data
    milo = w.animal_by_name("Milo")
    now = dt_util.utcnow()
    rows = w.sightings()
    rows.clear()
    for days, sid in ((9, "old"), (3, "mid"), (0, "new")):
        t = (now - timedelta(days=days, minutes=1)).isoformat()
        rows.append({"id": sid, "day": t[:10], "time": t, "animal": "Milo", "where": "Yard", "counted": True})
    since = dt_util.as_local(now - timedelta(days=7))  # a local time still compares right
    assert [s["id"] for s in w.counted_sightings(milo, since)] == ["mid", "new"]
    assert [s["id"] for s in w.counted_sightings(milo)] == ["old", "mid", "new"]
    assert [s["id"] for s in w.review_queue()] == ["new", "mid"]
    rows.insert(0, {"id": "timeless", "animal": "Milo"})  # a row without a time can't stall pruning
    w._prune(now)
    assert [s["id"] for s in rows] == ["old", "mid", "new"]


async def test_a_filled_in_priority_animal_is_not_counted(hass, watch, aioclient_mock):
    await _with_naming_detector(hass, watch, aioclient_mock, "Luna", 0.95, {"Luna": 0.5}, mode="fill_in")
    await trigger(hass, "yard")  # every model fails; the local model is sure it's the priority animal
    (event,) = watch["events"]
    assert (event.data["animal"], event.data["confidence"]) == ("Luna", "low")
    assert event.data["counted"] == "no"
