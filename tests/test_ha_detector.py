"""The local detector: skipping empty frames, its names, people and cars, and its page."""

from __future__ import annotations

from datetime import timedelta
from io import BytesIO
import json

from PIL import Image as Picture
import pytest

from custom_components.neighborhood_watch import dataset
from custom_components.neighborhood_watch.const import DOMAIN

from .test_ha_integration import FIRST, SECOND, trigger
from .helpers import _with_detector, _with_naming_detector, state, watch  # noqa: F401 - watch is a fixture


async def test_detector_shadow_records_and_scores(hass, watch, aioclient_mock):
    await _with_detector(hass, watch, "shadow", aioclient_mock, animal=0.05)
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    watch["ai"].say(SECOND, "Raccoon|high|na|na|")  # a pest is double-checked
    await trigger(hass, "yard")
    assert watch["ai"].calls == [FIRST, SECOND]  # shadow never skips
    agree = state(hass, "sensor.neighborhood_watch_detector_agreement")
    assert agree.state == "0.0"
    assert agree.attributes["misses"] == 1  # the AI saw a raccoon, the detector didn't
    assert state(hass, "sensor.yard_last_detection").attributes["detector"]["animal"] == 0.05


async def test_detector_skips_empty_frames(hass, watch, aioclient_mock):
    await _with_detector(hass, watch, "skip_empty", aioclient_mock)
    await trigger(hass, "yard")
    assert watch["ai"].calls == []
    (event,) = watch["events"]
    assert (event.data["animal"], event.data["models_used"]) == ("Nothing", "Local detector (no animal)")


async def test_detector_never_skips_in_missing_mode(hass, watch, aioclient_mock):
    await _with_detector(hass, watch, "skip_empty", aioclient_mock)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.luna_missing_mode"}, blocking=True)
    watch["ai"].say(FIRST, "None|high|na|na|")
    await trigger(hass, "yard")
    assert watch["ai"].calls == [FIRST]


async def test_detector_down_falls_back_to_ai(hass, watch, aioclient_mock):
    entry = watch["entry"]
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "detector_url": "http://vision:8765", "detector_mode": "skip_empty"}
    )
    await hass.async_block_till_done()
    aioclient_mock.post("http://vision:8765/detect", status=500)
    watch["ai"].say(FIRST, "None|high|na|na|")
    await trigger(hass, "yard")
    assert watch["ai"].calls == [FIRST]


async def test_detector_error_clears_and_an_odd_reply_is_no_answer(hass, watch, aioclient_mock, freezer):
    await _with_detector(hass, watch, "shadow", aioclient_mock, animal=0.5)
    w = watch["entry"].runtime_data
    w.data.setdefault("detector", {})["last_error"] = "old"
    watch["ai"].say(FIRST, "Deer|high|na|na|", "Deer|high|na|na|")
    await trigger(hass, "yard")
    assert "last_error" not in w.data["detector"]
    aioclient_mock.clear_requests()
    aioclient_mock.post("http://vision:8765/detect", json=[1, 2])
    aioclient_mock.get("http://vision:8765/inbox", json={"items": []})
    aioclient_mock.get("http://vision:8765/boxes", json={"total": 0, "items": []})
    freezer.tick(timedelta(minutes=4))
    await trigger(hass, "yard")
    assert w.data["detector"]["last_error"]
    assert watch["ai"].calls == [FIRST, FIRST]  # the check still ran


async def test_a_name_the_model_has_proved_skips_the_ai(hass, watch, aioclient_mock):
    await _with_naming_detector(hass, watch, aioclient_mock, "Milo", 0.9, {"Milo": 0.6})
    await trigger(hass, "yard")
    assert watch["ai"].calls == []
    (event,) = watch["events"]
    assert (event.data["animal"], event.data["confidence"]) == ("Milo", "high")
    assert event.data["models_used"] == "Local model (trained-5)"
    assert watch["entry"].runtime_data.local_week()[-1]["used"] is True


async def test_below_its_line_the_ai_still_looks(hass, watch, aioclient_mock):
    await _with_naming_detector(hass, watch, aioclient_mock, "Milo", 0.4, {"Milo": 0.6})
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    assert watch["ai"].calls == [FIRST]
    (row,) = watch["entry"].runtime_data.local_week()
    assert (row["used"], row["answer"]) == (False, "Milo")


async def test_priority_animals_always_go_to_the_ai(hass, watch, aioclient_mock):
    await _with_naming_detector(hass, watch, aioclient_mock, "Luna", 0.95, {"Luna": 0.5})
    watch["ai"].say(FIRST, "Luna|high|blotchy|white|")
    watch["ai"].say(SECOND, "Luna|high|blotchy|white|")
    await trigger(hass, "yard")
    assert watch["ai"].calls == [FIRST, SECOND]


async def test_the_model_fills_in_when_no_ai_answers(hass, watch, aioclient_mock):
    await _with_naming_detector(hass, watch, aioclient_mock, "Milo", 0.4, {}, mode="fill_in")
    await trigger(hass, "yard")  # every model fails
    (event,) = watch["events"]
    assert (event.data["animal"], event.data["confidence"]) == ("Milo", "low")
    assert "no AI answered" in event.data["models_used"]


async def test_names_are_never_used_when_turned_off(hass, watch, aioclient_mock):
    await _with_naming_detector(hass, watch, aioclient_mock, "Milo", 0.9, {"Milo": 0.6}, mode="off")
    await trigger(hass, "yard")
    (event,) = watch["events"]
    assert event.data["animal"] == "No answer"


async def test_while_an_animal_is_missing_the_ai_always_looks(hass, watch, aioclient_mock):
    # The local model may call the missing animal by a lookalike's name: nobody would be told.
    await _with_naming_detector(hass, watch, aioclient_mock, "Milo", 0.9, {"Milo": 0.6})
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.luna_missing_mode"}, blocking=True)
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    watch["ai"].say(SECOND, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    assert FIRST in watch["ai"].calls


async def test_the_names_own_score_is_what_is_held_to_the_line(hass, watch, aioclient_mock):
    await _with_naming_detector(hass, watch, aioclient_mock, "Milo", 0.9, {"Milo": 0.6})
    aioclient_mock.clear_requests()
    box = {"label": "animal", "name": "Milo", "confidence": 0.9, "name_confidence": 0.4, "box": [8, 6, 32, 24]}
    aioclient_mock.post("http://vision:8765/detect", json={"width": 64, "height": 48, "detections": [box]})
    aioclient_mock.get("http://vision:8765/health", json={"ok": True, "model": "trained-5", "names": ["Milo"], "sure": {"Milo": 0.6}})
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    assert watch["ai"].calls == [FIRST]  # an animal is surely there (0.9), but which one isn't (0.4)


async def test_boxes_and_names_from_the_detectors_page_are_applied_and_acknowledged(hass, watch, aioclient_mock):
    await _with_detector(hass, watch, "shadow", aioclient_mock)
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    await hass.async_block_till_done()
    sid = watch["events"][0].data["sighting_id"]
    w = watch["entry"].runtime_data
    row = w.find_sighting(sid, None)
    old = w.dataset_root / "2020-01-01" / "old1"  # a photo no sighting remembers any more
    old.parent.mkdir(parents=True)
    old.with_suffix(".jpg").write_bytes(b"x")
    old.with_suffix(".json").write_text(json.dumps({"id": "old1", "label": "Nothing", "labelled_by": "right"}))
    inbox = [
        {"id": sid, "day": row["day"], "box": [0.2, 0.3, 0.6, 0.7], "answer": "Person", "time": 11.5},
        {"id": "old1", "day": "2020-01-01", "box": [0.1, 0.1, 0.5, 0.5], "answer": "pepper", "time": 12.5},
        {"id": "gone", "day": "2020-01-01", "box": [0.1, 0.1, 0.5, 0.5], "time": 13.5},  # no such photo: dropped
    ]
    aioclient_mock.clear_requests()  # the empty inbox the helper set up
    aioclient_mock.get("http://vision:8765/inbox", json={"items": inbox})
    aioclient_mock.get("http://vision:8765/boxes", json={"total": 0, "items": []})
    aioclient_mock.post("http://vision:8765/inbox/ack", json={"done": 3})
    await w._pull_marks()
    mine = json.loads(next(w.dataset_root.glob(f"{row['day']}/{sid}.json")).read_text())
    assert mine["user_box"] == [0.2, 0.3, 0.6, 0.7] and mine["label"] == "Nothing" and mine["empty_reason"] == "Person"
    assert w.find_sighting(sid, None)["empty_reason"] == "Person"  # the sighting took it like an answer in the card
    other = json.loads(old.with_suffix(".json").read_text())
    assert other["user_box"] == [0.1, 0.1, 0.5, 0.5] and other["label"] in ("Pepper", "Pepper".title())
    acks = [c for c in aioclient_mock.mock_calls if str(c[1]).endswith("/inbox/ack")]
    assert sorted((i["id"], i["time"]) for i in acks[-1][2]["applied"]) == sorted([("gone", 13.5), ("old1", 12.5), (sid, 11.5)])


async def test_an_inbox_that_cannot_be_fetched_changes_nothing(hass, watch, aioclient_mock):
    await _with_detector(hass, watch, "shadow", aioclient_mock)
    aioclient_mock.get("http://vision:8765/inbox", exc=TimeoutError)
    aioclient_mock.get("http://vision:8765/boxes", json={"total": 0, "items": []})
    await watch["entry"].runtime_data._pull_marks()
    assert not any(str(c[1]).endswith("/inbox/ack") for c in aioclient_mock.mock_calls)


async def _with_people_detector(hass, watch, aioclient_mock, person, animal=0.0, clear=None):
    await _with_naming_detector(hass, watch, aioclient_mock, "Milo", animal, {})
    aioclient_mock.clear_requests()
    found = [{"label": "person", "confidence": person, "box": [1, 2, 30, 40]}]
    if animal:
        found.append({"label": "animal", "confidence": animal, "box": [8, 6, 32, 24]})
    aioclient_mock.post("http://vision:8765/detect", json={"width": 64, "height": 48, "detections": found})
    aioclient_mock.get(
        "http://vision:8765/health", json={"ok": True, "model": "trained-8", "clear": clear or {}}
    )
    aioclient_mock.get("http://vision:8765/inbox", json={"items": []})
    aioclient_mock.get("http://vision:8765/boxes", json={"total": 0, "items": []})


async def test_a_photo_proved_to_hold_only_a_person_skips_the_ai(hass, watch, aioclient_mock):
    await _with_people_detector(hass, watch, aioclient_mock, 0.9, clear={"person": 0.7})
    await trigger(hass, "yard")
    assert watch["ai"].calls == []
    (event,) = watch["events"]
    assert (event.data["animal"], event.data["confidence"]) == ("Nothing", "high")
    assert event.data["models_used"] == "Local model (trained-8): person, no animal"
    row = watch["entry"].runtime_data.sightings()[-1]
    assert row["seen"] == ["person"]


@pytest.mark.parametrize(
    ("person", "animal", "clear"),
    [(0.6, 0.0, {"person": 0.7}), (0.9, 0.3, {"person": 0.7}), (0.9, 0.0, {})],
)
async def test_the_ai_still_looks_without_that_proof_or_with_an_animal(
    hass, watch, aioclient_mock, person, animal, clear
):
    await _with_people_detector(hass, watch, aioclient_mock, person, animal, clear)
    await trigger(hass, "yard")
    assert watch["ai"].calls[:1] == [FIRST]


@pytest.mark.parametrize(
    ("score", "line", "size", "asked", "level"),
    [
        (0.95, 0.4, 24, False, "high"),
        (0.82, 0.4, 24, False, "medium"),
        (0.6, 0.4, 24, True, None),  # past its line, but too weak a score to stand alone
        (0.95, 0.4, 3, True, None),  # a speck: 3 x 3 of 64 x 48 is under 0.4% of the picture
        (0.85, 0.9, 24, True, None),
    ],
)
async def test_the_levels_of_the_models_own_name(hass, watch, aioclient_mock, score, line, size, asked, level):
    await _with_naming_detector(hass, watch, aioclient_mock, "Milo", score, {"Milo": line})
    aioclient_mock.clear_requests()
    box = {"label": "animal", "name": "Milo", "confidence": score, "box": [8, 6, 8 + size, 6 + size]}
    aioclient_mock.post("http://vision:8765/detect", json={"width": 64, "height": 48, "detections": [box]})
    aioclient_mock.get("http://vision:8765/health", json={"ok": True, "model": "trained-5", "sure": {"Milo": line}})
    aioclient_mock.get("http://vision:8765/inbox", json={"items": []})
    aioclient_mock.get("http://vision:8765/boxes", json={"total": 0, "items": []})
    watch["ai"].say(FIRST, "Milo|low|na|na|")
    watch["ai"].say(SECOND, "Milo|low|na|na|")
    await trigger(hass, "yard")
    assert bool(watch["ai"].calls) is asked
    if level:
        (event,) = watch["events"]
        assert event.data["confidence"] == level


@pytest.mark.parametrize(
    ("local", "score", "first", "second", "level"),
    [
        (None, 0, "Raccoon|high|na|na|", None, "medium"),  # one AI model's word
        (None, 0, "Raccoon|high|na|na|", "Raccoon|high|na|na|", "high"),  # both say it
        ("Raccoon", 0.6, "Raccoon|high|na|na|", None, "high"),  # the local model sees it too
        ("Milo", 0.8, "Raccoon|high|na|na|", "Raccoon|high|na|na|", "medium"),  # it sees another
        ("Raccoon", 0.3, "Raccoon|high|na|na|", None, "medium"),  # too faint to back anything
    ],
)
async def test_three_bars_only_when_backed_up(hass, watch, aioclient_mock, local, score, first, second, level):
    await _with_naming_detector(hass, watch, aioclient_mock, local or "Milo", score, {})
    aioclient_mock.clear_requests()
    box = {"label": "animal", "confidence": max(score, 0.5), "box": [8, 6, 32, 24]}
    if local:
        box.update(name=local, name_confidence=score)
    aioclient_mock.post("http://vision:8765/detect", json={"width": 64, "height": 48, "detections": [box]})
    aioclient_mock.get("http://vision:8765/health", json={"ok": True, "sure": {}})
    aioclient_mock.get("http://vision:8765/inbox", json={"items": []})
    aioclient_mock.get("http://vision:8765/boxes", json={"total": 0, "items": []})
    watch["ai"].say(FIRST, first)
    if second:
        watch["ai"].say(SECOND, second)
    await trigger(hass, "yard")
    (event,) = watch["events"]
    assert (event.data["animal"], event.data["confidence"]) == ("Raccoon", level)


async def test_photos_waiting_for_a_box_are_listed_drawn_and_skipped(hass, watch, aioclient_mock, hass_client):
    await _with_detector(hass, watch, "shadow", aioclient_mock)
    w = watch["entry"].runtime_data
    day = w.dataset_root / "2026-01-01"
    picture = BytesIO()
    Picture.new("RGB", (1280, 720), "gray").save(picture, "JPEG")
    for sid in ("aaa", "bbb", "ccc"):
        dataset.save_sample(w.dataset_root, day.name, sid, picture.getvalue(), {"id": sid, "label": "Milo"})
    listed = [
        {"id": sid, "day": day.name, "name": "Milo", "camera": "yard", "time": "2026-01-01T02:00:00"}
        for sid in ("aaa", "bbb", "ccc")
    ]
    bad = {"id": "../x", "day": "..", "name": "Milo"}
    aioclient_mock.clear_requests()
    aioclient_mock.get("http://vision:8765/inbox", json={"items": []})
    aioclient_mock.get("http://vision:8765/boxes", json={"total": 4, "items": [*listed, bad]})
    await w._pull_marks()
    await hass.async_block_till_done()
    need = hass.states.get("sensor.neighborhood_watch_to_review").attributes["need_box"]
    assert need["total"] == 3 and [i["id"] for i in need["items"]] == ["aaa", "bbb", "ccc"]
    assert need["items"][0]["where"] == "Yard"
    # Its picture can be asked for although no sighting remembers it.
    client = await hass_client()
    response = await client.get("/api/neighborhood_watch/frame/aaa/small")
    assert response.status == 200
    with Picture.open(BytesIO(await response.read())) as small:
        assert small.size == (640, 360)
    for data in ({"sighting_id": "aaa", "box": [0.1, 0.1, 0.4, 0.4]}, {"sighting_id": "bbb", "skip": True}):
        result = await hass.services.async_call(DOMAIN, "mark_animal", data, blocking=True, return_response=True)
        assert result["marked"] == data["sighting_id"]
    assert json.loads((day / "aaa.json").read_text())["user_box"] == [0.1, 0.1, 0.4, 0.4]
    skipped = json.loads((day / "bbb.json").read_text())
    assert skipped["box_skip"] is True and "user_box" not in skipped
    # The detector's list hasn't caught up yet: they don't come back.
    await w._pull_marks()
    need = w.need_box_view()
    assert need["total"] == 1 and [i["id"] for i in need["items"]] == ["ccc"]
    # "Can't box it" pressed on the detector's own page arrives through its inbox.
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        "http://vision:8765/inbox", json={"items": [{"id": "ccc", "day": day.name, "skip_box": True, "time": 1}]}
    )
    aioclient_mock.post("http://vision:8765/inbox/ack", json={"done": 1})
    aioclient_mock.get("http://vision:8765/boxes", status=404)  # an older detector has no list
    await w._pull_marks()
    assert json.loads((day / "ccc.json").read_text())["box_skip"] is True
    assert w.need_box_view() == {"total": 0, "items": []}


async def test_the_nas_ai_is_a_model_that_asks_the_vision_service(hass, watch, aioclient_mock, tmp_path):
    from homeassistant.components import ai_task
    from homeassistant.components.conversation import Attachment
    from homeassistant.exceptions import HomeAssistantError

    assert hass.states.get("ai_task.neighborhood_watch_nas_ai") is None  # no vision service set yet
    aioclient_mock.get("http://vision:8765/llm", json={"ok": True, "configured": True})
    await _with_detector(hass, watch, "shadow", aioclient_mock)
    entity = hass.data[ai_task.DATA_COMPONENT].get_entity("ai_task.neighborhood_watch_nas_ai")
    assert entity is not None
    photo = tmp_path / "frame.jpg"
    photo.write_bytes(b"jpegbytes")
    task = ai_task.GenDataTask(
        name="check", instructions="Who is it?", attachments=[Attachment("media-source://x", "image/jpeg", photo)]
    )
    chat = type("Chat", (), {"conversation_id": "c1"})()

    aioclient_mock.post("http://vision:8765/ask", json={"text": " Milo \n", "ms": 900})
    result = await entity._async_generate_data(task, chat)
    assert result.data == "Milo"
    sent = [c for c in aioclient_mock.mock_calls if str(c[1]).endswith("/ask")][-1][2]
    assert sent["prompt"] == "Who is it?"
    import base64

    assert base64.b64decode(sent["images"][0]) == b"jpegbytes"

    aioclient_mock.clear_requests()
    aioclient_mock.post("http://vision:8765/ask", status=502, json={"error": "could not reach the model"})
    with pytest.raises(HomeAssistantError, match="could not reach the model"):
        await entity._async_generate_data(task, chat)


async def test_no_nas_ai_without_a_local_model(hass, watch, aioclient_mock):
    aioclient_mock.get("http://vision:8765/llm", json={"ok": False, "configured": False})
    await _with_detector(hass, watch, "shadow", aioclient_mock)
    assert hass.states.get("ai_task.neighborhood_watch_nas_ai") is None
