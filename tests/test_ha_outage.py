"""Telling somebody when the detector or the NAS AI stops answering."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.neighborhood_watch.const import DOMAIN

from .helpers import _with_detector, watch  # noqa: F401 - watch is a fixture

NAS = "ai_task.neighborhood_watch_nas_ai"
URL = "http://vision:8765"


async def pass_time(hass, freezer, minutes=5):
    freezer.tick(timedelta(minutes=minutes))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)


def answers(mock, detector=True, nas=True):
    mock.clear_requests()
    mock.get(f"{URL}/inbox", json={"items": []})
    mock.get(f"{URL}/boxes", json={"total": 0, "items": []})
    mock.get(f"{URL}/wake", json={})
    mock.get(f"{URL}/llm", json={"ok": True, "configured": True})
    if detector:
        mock.post(f"{URL}/detect", json={"width": 320, "height": 240, "ms": 5, "device": "GPU", "detections": []})
    else:
        mock.post(f"{URL}/detect", exc=TimeoutError())
    if nas:
        mock.post(f"{URL}/ask", json={"text": "ready", "ms": 5})
    else:
        mock.post(f"{URL}/ask", status=502, json={"error": "could not reach the model"})


def issue(hass, key):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{key}_silent")


async def test_a_detector_that_stops_answering_is_told_once_and_again_when_back(hass, watch, aioclient_mock, freezer):
    await _with_detector(hass, watch, "shadow", aioclient_mock)
    answers(aioclient_mock)
    await pass_time(hass, freezer)
    assert not watch["sent"] and issue(hass, "detector") is None
    answers(aioclient_mock, detector=False)
    await pass_time(hass, freezer, 15)
    assert not watch["sent"]  # one failure is not an outage
    await pass_time(hass, freezer)
    assert {s["to"] for s in watch["sent"]} == {"ann", "bo"}  # nobody known to be an administrator: everyone
    first = watch["sent"][0]
    assert first["title"] == "The local detector has stopped answering"
    assert "No answer since" in first["message"]
    assert first["data"]["push"]["interruption-level"] == "active" and "image" not in first["data"]
    assert issue(hass, "detector") is not None
    await pass_time(hass, freezer)
    assert len(watch["sent"]) == 2  # said once
    answers(aioclient_mock)
    await pass_time(hass, freezer)
    assert len(watch["sent"]) == 4
    assert watch["sent"][-1]["title"] == "The local detector is answering again"
    assert watch["sent"][-1]["data"]["tag"] == first["data"]["tag"]  # replaces the first one
    assert issue(hass, "detector") is None


async def test_only_administrators_are_told(hass, watch, aioclient_mock, freezer):
    admin = await hass.auth.async_create_user("Ann", group_ids=["system-admin"])
    other = await hass.auth.async_create_user("Bo", group_ids=["system-users"])
    hass.states.async_set("person.ann", "home", {"user_id": admin.id})
    hass.states.async_set("person.bo", "home", {"user_id": other.id})
    await _with_detector(hass, watch, "shadow", aioclient_mock)
    answers(aioclient_mock, detector=False)
    await pass_time(hass, freezer)
    await pass_time(hass, freezer)
    assert [s["to"] for s in watch["sent"]] == ["ann"]


async def test_the_nas_ai_is_watched_when_used_and_put_back_to_work(hass, watch, aioclient_mock, freezer):
    entry = watch["entry"]
    answers(aioclient_mock, nas=False)
    options = {**entry.options, "detector_url": URL, "detector_mode": "shadow"}
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.async_block_till_done()
    await pass_time(hass, freezer)
    await pass_time(hass, freezer)
    assert not watch["sent"]  # not one of the models in use
    hass.config_entries.async_update_entry(entry, options={**options, "first_look": [NAS, *options["first_look"]]})
    await hass.async_block_till_done()
    await pass_time(hass, freezer)
    await pass_time(hass, freezer)
    assert watch["sent"][0]["title"] == "The NAS AI has stopped answering"
    assert issue(hass, "nas_ai").translation_placeholders["error"] == "could not reach the model"
    w = entry.runtime_data
    w._resting[NAS] = dt_util.utcnow() + timedelta(hours=1)
    answers(aioclient_mock)
    await pass_time(hass, freezer)
    assert not w._is_resting(NAS)
    assert issue(hass, "nas_ai") is None


async def test_an_outage_outlives_a_reload_without_being_told_twice(hass, watch, aioclient_mock, freezer):
    await _with_detector(hass, watch, "shadow", aioclient_mock)
    answers(aioclient_mock, detector=False)
    await pass_time(hass, freezer)
    await pass_time(hass, freezer)
    told = len(watch["sent"])
    assert told
    assert await hass.config_entries.async_reload(watch["entry"].entry_id)
    await hass.async_block_till_done()
    assert issue(hass, "detector") is not None
    await pass_time(hass, freezer)
    assert len(watch["sent"]) == told
    # The detector switched off in the settings: nothing left to report.
    entry = watch["entry"]
    hass.config_entries.async_update_entry(entry, options={**entry.options, "detector_url": ""})
    await hass.async_block_till_done()
    assert issue(hass, "detector") is None
