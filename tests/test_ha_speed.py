"""Getting the name out sooner: early "Likely" alerts, asking another model when one is slow,
step timings, and reference photos picked on the detector's page."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from .test_ha_integration import FIRST, SECOND, trigger
from .helpers import _with_naming_detector, state, watch  # noqa: F401 - watch is a fixture


async def _guessing_detector(hass, watch, aioclient_mock, accuracy, mode=None):
    """The local model says Milo, below any trusted line; [right, test photos] as given."""
    await _with_naming_detector(hass, watch, aioclient_mock, "Milo", 0.7, {})
    if mode:
        entry = watch["entry"]
        hass.config_entries.async_update_entry(entry, options={**entry.options, "early_alert": mode})
        await hass.async_block_till_done()
    aioclient_mock.clear_requests()
    box = {"label": "animal", "name": "Milo", "names": {"Milo": 0.7}, "confidence": 0.7, "box": [8, 6, 32, 24]}
    aioclient_mock.post("http://vision:8765/detect", json={"width": 64, "height": 48, "detections": [box]})
    aioclient_mock.get(
        "http://vision:8765/health",
        json={"ok": True, "model": "trained-5", "names": ["Milo"], "sure": {}, "accuracy": {"Milo": accuracy}},
    )
    aioclient_mock.get("http://vision:8765/inbox", json={"items": []})
    aioclient_mock.get("http://vision:8765/boxes", json={"total": 0, "items": []})
    watch["sent"].clear()


def _to(watch, who="bo"):
    return [s for s in watch["sent"] if s["to"] == who]


async def test_a_likely_alert_goes_first_and_the_answer_replaces_it(hass, watch, aioclient_mock):
    await _guessing_detector(hass, watch, aioclient_mock, [9, 10])
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    early, final = _to(watch)
    assert early["title"] == "Likely Milo — Yard"
    assert "actions" not in early["data"] and early["data"]["push"]["interruption-level"] == "active"
    assert final["title"] != early["title"] and final["data"]["tag"] == early["data"]["tag"]
    assert final["data"]["alert_once"] is True  # it agrees: no second sound
    timing = state(hass, "sensor.neighborhood_watch_ai_calls_today").attributes["timing"]
    assert timing["early_alerts"] == 1 and timing["ai"]["checks"] == 1


async def test_a_wrong_guess_is_taken_off_the_phone(hass, watch, aioclient_mock):
    await _guessing_detector(hass, watch, aioclient_mock, [9, 10])
    watch["ai"].say(FIRST, "Nothing|high|na|na|")
    await trigger(hass, "yard")
    early, cleared = _to(watch)
    assert cleared == {"to": "bo", "message": "clear_notification", "data": {"tag": early["data"]["tag"]}}


@pytest.mark.parametrize(
    ("accuracy", "mode", "early"),
    [([5, 10], None, False), ([5, 5], None, False), ([5, 10], "any", True), ([9, 10], "off", False)],
)
async def test_which_guesses_are_sent_early(hass, watch, aioclient_mock, accuracy, mode, early):
    await _guessing_detector(hass, watch, aioclient_mock, accuracy, mode)
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    assert any(s.get("title", "").startswith("Likely") for s in watch["sent"]) is early


async def test_a_slow_model_gets_company_and_the_first_answer_wins(hass, watch, freezer):
    entry = watch["entry"]
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "first_look": [FIRST, SECOND], "hedge_seconds": 5}
    )
    await hass.async_block_till_done()
    release, asked = asyncio.Event(), []

    async def handle(call):
        model = call.data["entity_id"]
        asked.append(model)
        if model == FIRST and asked.count(FIRST) == 1:
            await release.wait()
        return {"conversation_id": "x", "data": "Milo|high|uniform|black|"}

    from homeassistant.core import SupportsResponse

    hass.services.async_register("ai_task", "generate_data", handle, supports_response=SupportsResponse.ONLY)
    try:
        engine = entry.runtime_data
        asking = hass.async_create_task(engine._identify(engine.cameras["yard"]))
        for _ in range(60):  # the test clock only moves when told to
            for _ in range(20):
                await asyncio.sleep(0)
            if asking.done():
                break
            freezer.tick(timedelta(seconds=1))
        assert asking.done(), asked
        verdict, models = asking.result()
        assert verdict.animal == "Milo" and asked[:2] == [FIRST, SECOND]
        assert models.startswith(engine._model_label(SECOND, 1))  # the second one answered
    finally:
        release.set()
        await hass.async_block_till_done(wait_background_tasks=True)


async def test_a_photo_picked_on_the_detectors_page_becomes_the_reference(hass, watch, aioclient_mock):
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    engine = watch["entry"].runtime_data
    row = engine.sightings()[-1]
    milo = engine.animal_by_name("Milo")
    assert not engine.has_reference(milo)
    item = {"id": row["id"], "day": row["day"], "time": 1, "reference": "Milo", "reference_box": [0.1, 0.1, 0.9, 0.9]}
    assert await engine._apply_mark(item) is True
    await hass.async_block_till_done()
    assert engine.has_reference(milo)
    # Not one of your animals, or a nonsense box: dealt with, nothing saved.
    assert await engine._apply_mark({**item, "reference": "Raccoon"}) is True
    assert await engine._apply_mark({**item, "reference_box": None}) is True
