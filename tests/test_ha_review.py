"""Your answers: To review, corrections, undo, the Activity list and the saved photos."""

from __future__ import annotations

from io import BytesIO
from PIL import Image as Picture
import time
import json
from datetime import datetime, timedelta
from unittest.mock import patch
import pytest

from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.neighborhood_watch.const import DOMAIN
from .test_ha_integration import FIRST, NIGHT, SECOND, trigger
from .helpers import _with_detector, _with_naming_detector, kinds, state, watch  # noqa: F401 - watch is a fixture


async def test_alerts_reach_everyone_with_buttons(hass, watch):
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    await trigger(hass, "yard")
    assert sorted(m["to"] for m in watch["sent"]) == ["ann", "bo"]
    msg = watch["sent"][0]
    assert msg["title"] == "Pest: possible Raccoon — Yard"
    assert "Lights" not in msg["message"]  # the yard has no deterrent
    data = msg["data"]
    assert data["push"] == {"interruption-level": "active"}
    assert data["image"].startswith("https://example.ui.nabu.casa/local/neighborhood_watch/")
    assert data["image"].split("?")[0].endswith(f"/{watch['watch'].data['www_secret']}/yard.jpg")
    titles = [a["title"] for a in data["actions"]]
    assert titles == ["✓ Right", "? Not sure", "… Other"]
    assert data["actions"][2]["behavior"] == "textInput"  # Other opens a box to type in
    assert "url" not in data  # no review page set: tapping the alert opens the app as usual


async def test_review_page_opens_even_without_buttons(hass, watch):
    entry = watch["entry"]
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "review_page": "/lovelace/pets#review", "correction_buttons": False}
    )
    await hass.async_block_till_done()
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    await trigger(hass, "yard")
    data = watch["sent"][-1]["data"]
    assert "actions" not in data
    assert data["url"] == data["clickAction"] == "/lovelace/pets#review"


async def test_other_takes_it_off_the_animal_and_keeps_it_for_review(hass, watch):
    entry = watch["entry"]
    hass.config_entries.async_update_entry(entry, options={**entry.options, "review_page": "/lovelace/pets#review"})
    await hass.async_block_till_done()
    before = state(hass, "sensor.milo_last_seen").state
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    data = watch["sent"][-1]["data"]
    assert data["url"] == data["clickAction"] == "/lovelace/pets#review"
    prefix, _, sid = data["actions"][2]["action"].split("|")
    assert state(hass, "sensor.milo_last_seen").state != before
    hass.bus.async_fire("mobile_app_notification_action", {"action": f"{prefix}|other|{sid}"})
    await hass.async_block_till_done()
    assert state(hass, "sensor.milo_last_seen").state == before  # off Milo's tracking
    queue = state(hass, "sensor.neighborhood_watch_to_review").attributes["items"]
    assert sid in [i["id"] for i in queue]  # still waiting for what it was
    await hass.services.async_call(DOMAIN, "correct", {"sighting_id": sid, "answer": "Raccoon"}, blocking=True)
    await hass.async_block_till_done()
    queue = state(hass, "sensor.neighborhood_watch_to_review").attributes["items"]
    assert sid not in [i["id"] for i in queue]


async def test_other_with_a_typed_answer_corrects_the_sighting(hass, watch):
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    prefix, _, sid = watch["sent"][-1]["data"]["actions"][2]["action"].split("|")
    with patch.object(watch["watch"], "async_correct") as correct:
        for text in (" fox ", "luna", "", None):
            event = {"action": f"{prefix}|other|{sid}"}
            if text is not None:
                event["reply_text"] = text
            hass.bus.async_fire("mobile_app_notification_action", event)
            await hass.async_block_till_done()
    # Typed: the kind or the animal's own spelling. Sent empty: it waits in To review.
    assert [c.args for c in correct.call_args_list] == [
        (sid, None, "Fox"), (sid, None, "Luna"), (sid, None, "other"), (sid, None, "other")
    ]


async def test_an_older_alerts_typed_reply_still_corrects_the_sighting(hass, watch):
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    await trigger(hass, "yard")
    # Alerts sent before "Other…" replaced it may still carry the typed reply: it keeps working.
    prefix, _, sid = watch["sent"][0]["data"]["actions"][0]["action"].split("|")
    action = f"{prefix}|was|{sid}"
    with patch.object(watch["watch"], "async_correct") as correct:
        hass.bus.async_fire("mobile_app_notification_action", {"action": action, "reply_text": " fox "})
        await hass.async_block_till_done()
        hass.bus.async_fire("mobile_app_notification_action", {"action": action, "reply_text": "milo"})
        await hass.async_block_till_done()
        hass.bus.async_fire("mobile_app_notification_action", {"action": action, "reply_text": "  "})
        await hass.async_block_till_done()
    # Matched to the wildlife kind and the animal's own spelling; an empty reply is ignored.
    assert [c.args for c in correct.call_args_list] == [(sid, None, "Fox"), (sid, None, "Milo")]


async def test_unsure_motion_near_the_house(hass, watch):
    watch["ai"].say(FIRST, "None|low|na|na|")
    watch["ai"].say(SECOND, "None|low|na|na|")
    await trigger(hass, "garage")
    assert {m["title"] for m in watch["sent"]} == {"Unsure motion — Garage"}


async def test_training_sample_saved_and_labelled_by_phone_button(hass, watch):
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    row = watch["watch"].sightings()[-1]
    root = watch["watch"].dataset_root / row["day"]
    meta = json.loads((root / f"{row['id']}.json").read_text())
    assert meta["ai_animal"] == "Milo" and meta["label"] is None
    assert (root / f"{row['id']}.jpg").exists()

    hass.bus.async_fire("mobile_app_notification_action", {"action": f"NW|right|{row['id']}"})
    await hass.async_block_till_done()
    meta = json.loads((root / f"{row['id']}.json").read_text())
    assert (meta["label"], meta["labelled_by"]) == ("Milo", "right")


async def test_its_luna_button_moves_tracking(hass, watch):
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    assert state(hass, "sensor.milo_location").state == "Yard"
    sid = watch["watch"].sightings()[-1]["id"]
    hass.bus.async_fire("mobile_app_notification_action", {"action": f"NW|was|{sid}", "reply_text": "luna"})
    await hass.async_block_till_done()
    assert state(hass, "sensor.luna_location").state == "Yard"
    assert state(hass, "sensor.luna_last_confirmed").state != "unknown"
    assert state(hass, "sensor.milo_location").state == "Yard"  # seeded known last seen
    assert state(hass, "sensor.milo_sightings_tonight").state == "0"
    assert state(hass, "binary_sensor.luna_confirmed_on_camera").state == "off"  # never feeds


async def test_correct_service_wrong_and_nothing(hass, watch):
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    await trigger(hass, "yard")
    result = await hass.services.async_call(
        DOMAIN, "correct", {"answer": "nothing", "camera": "Yard"}, blocking=True, return_response=True
    )
    assert result["was"] == "Raccoon"
    assert "Raccoon" not in kinds(hass)
    assert state(hass, "binary_sensor.neighborhood_watch_pest_on_camera").state == "off"


async def test_a_reason_for_nothing_is_nothing_with_the_reason_kept_and_can_be_undone(hass, watch):
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    await trigger(hass, "yard")
    result = await hass.services.async_call(
        DOMAIN, "correct", {"answer": "leaves or wind", "camera": "Yard"}, blocking=True, return_response=True
    )
    row = watch["watch"].sightings()[-1]
    assert result["corrected"]["animal"] == "Nothing" and row["empty_reason"] == "Leaves or wind"
    assert "Raccoon" not in kinds(hass)
    assert "Leaves or wind" in state(hass, "sensor.neighborhood_watch_to_review").attributes["reasons"]
    await hass.services.async_call(DOMAIN, "undo_last_answer", {}, blocking=True, return_response=True)
    assert "empty_reason" not in watch["watch"].sightings()[-1]
    await hass.services.async_call(DOMAIN, "correct", {"answer": "nothing", "camera": "Yard"}, blocking=True, return_response=True)
    assert "empty_reason" not in watch["watch"].sightings()[-1]


async def test_correct_accepts_any_animal_name(hass, watch):
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    await trigger(hass, "yard")
    result = await hass.services.async_call(DOMAIN, "correct", {"answer": "great blue heron"}, blocking=True, return_response=True)
    assert result["corrected"]["animal"] == "Great Blue Heron"


async def test_review_queue_and_unsure(hass, watch, freezer):
    watch["ai"].say(FIRST, "Milo|high|uniform|black|", "None|high|na|na|", "Raccoon|high|na|na|")
    await trigger(hass, "yard")
    freezer.tick(timedelta(minutes=4))
    await trigger(hass, "yard")  # a confident "nothing": not queued
    freezer.tick(timedelta(minutes=4))
    await trigger(hass, "yard")
    queue = state(hass, "sensor.neighborhood_watch_to_review")
    assert queue.state == "2"
    items = queue.attributes["items"]
    assert [i["animal"] for i in items] == ["Raccoon", "Milo"]
    # "It was…" offers your animals and every wildlife kind, not only ones seen so far.
    choices = queue.attributes["choices"]
    assert {"Milo", "Raccoon", "Fox", "Deer"} <= set(choices)
    assert {"Unknown Cat", "Unknown Dog", "Unknown Animal"} <= set(choices)
    assert len(choices) == len(set(choices))
    await hass.services.async_call(DOMAIN, "correct", {"answer": "unsure", "sighting_id": items[0]["id"]}, blocking=True, return_response=True)
    await hass.services.async_call(DOMAIN, "correct", {"answer": "right", "sighting_id": items[1]["id"]}, blocking=True, return_response=True)
    assert state(hass, "sensor.neighborhood_watch_to_review").state == "0"
    assert kinds(hass)["Raccoon"]["where"] == "Yard"  # unsure changes nothing


async def test_correct_to_listed_wildlife_that_is_not_set_up(hass, watch):
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    await trigger(hass, "yard")
    result = await hass.services.async_call(DOMAIN, "correct", {"answer": "squirrel"}, blocking=True, return_response=True)
    assert result["corrected"]["animal"] == "Squirrel" and result["was"] == "Raccoon"
    assert "Raccoon" not in kinds(hass) and "Squirrel" in kinds(hass)


async def test_move_training_data_into_the_new_folder(hass, watch, tmp_path):
    w = watch["watch"]
    old = tmp_path / "old_dataset"
    (old / "2026-10-14").mkdir(parents=True)
    (old / "2026-10-14" / "abc.jpg").write_bytes(b"jpg")
    (old / "2026-10-14" / "abc.json").write_text("{}")
    result = await hass.services.async_call(
        DOMAIN, "move_training_data", {"from": [str(old)]}, blocking=True, return_response=True
    )
    assert result == {"moved": 1}
    assert (w.dataset_root / "2026-10-14" / "abc.jpg").read_bytes() == b"jpg"
    assert not (old / "2026-10-14").exists()


def test_crop_to_the_detected_animal(tmp_path):
    from io import BytesIO

    from PIL import Image as PILImage

    from custom_components.neighborhood_watch import dataset

    buffer = BytesIO()
    PILImage.new("RGB", (1280, 720), (90, 90, 90)).save(buffer, "JPEG")
    meta = {"detector": {"boxes": [{"confidence": 0.8, "box": [300, 200, 340, 240]}], "size": [640, 360]}}
    dataset.save_sample(tmp_path, "2026-10-16", "abc", buffer.getvalue(), meta)
    with PILImage.open(BytesIO(dataset.read_crop(tmp_path, "2026-10-16", "abc"))) as crop:
        assert crop.width < 1280 and abs(crop.width / crop.height - 4 / 3) < 0.02
    meta["detector"]["boxes"] = []
    dataset.save_sample(tmp_path, "2026-10-16", "def", buffer.getvalue(), meta)
    with PILImage.open(BytesIO(dataset.read_crop(tmp_path, "2026-10-16", "def"))) as full:
        assert full.width == 1280


def test_reference_photo_from_an_iphone_heic(tmp_path):
    from io import BytesIO

    from PIL import Image as PILImage
    from pillow_heif import register_heif_opener

    from custom_components.neighborhood_watch.engine import save_reference

    register_heif_opener()
    buffer = BytesIO()
    PILImage.new("RGB", (2400, 1800), (200, 180, 160)).save(buffer, "HEIF")
    save_reference(buffer.getvalue(), tmp_path / "luna.jpg")
    with PILImage.open(tmp_path / "luna.jpg") as saved:
        assert saved.format == "JPEG" and max(saved.size) == 1280


async def test_an_older_sighting_recorded_late_does_not_move_the_animal_back(hass, watch):
    from custom_components.neighborhood_watch import engine, logic

    w = watch["watch"]
    milo = logic.Verdict("Milo", logic.HIGH, "na", "", "", "milo|high|na|na|", "")
    newer = dt_util.utcnow()
    older = newer - timedelta(minutes=1)
    # The garage's check took its snapshot later but recorded first.
    await w._record(engine.Check(w.cameras["garage"], milo, "test", None, newer))
    await w._record(engine.Check(w.cameras["yard"], milo, "test", None, older))
    state = w.animal_state(w.animal_by_name("Milo"))
    assert state["last_seen"] == newer.isoformat() and state["location"] == "Garage"
    assert state["on_camera_where"] == "Garage"
    assert w.data["last_sighting"]["camera"] == "Garage"
    times = [s["time"] for s in w.sightings()]
    assert times == sorted(times) and [s["where"] for s in w.sightings()][-2:] == ["Yard", "Garage"]


async def test_state_of_removed_cameras_and_animals_is_forgotten(hass, watch):
    entry = watch["entry"]
    w = watch["watch"]
    w.data["cameras"]["gone"] = {"current": "Milo"}
    w.data["animals"]["gone"] = {"last_seen": None}
    ann = w.recipients[0]
    w.data["critical"]["person:gone"] = False
    w.data["critical"][ann.switch_key] = False
    w.data["alert_off"] = {"gone": [ann.subentry_id], w.alert_list[0]["id"]: [ann.subentry_id, "nobody"]}
    w.data["missing"]["gone"] = True
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    data = entry.runtime_data.data
    assert "gone" not in data["cameras"] and "gone" not in data["animals"] and "gone" not in data["missing"]
    assert data["critical"] == {ann.switch_key: False}
    assert data["alert_off"] == {w.alert_list[0]["id"]: [ann.subentry_id]}  # deleted alerts and people go


def test_crop_falls_back_to_the_whole_frame(tmp_path):
    from io import BytesIO

    from PIL import Image as PILImage

    from custom_components.neighborhood_watch import dataset

    buffer = BytesIO()
    PILImage.new("RGB", (320, 240), (90, 90, 90)).save(buffer, "JPEG")
    dataset.save_sample(tmp_path, "2026-10-16", "nobox", buffer.getvalue(), {"detector": {"boxes": [{"confidence": 0.9}]}})
    assert dataset.read_crop(tmp_path, "2026-10-16", "nobox") == dataset.read_frame(tmp_path, "2026-10-16", "nobox")
    (tmp_path / "2026-10-16" / "bad.jpg").write_bytes(b"not a picture")
    (tmp_path / "2026-10-16" / "bad.json").write_text(json.dumps({"detector": {"boxes": [{"box": [1, 2, 3, 4]}]}}))
    assert dataset.read_crop(tmp_path, "2026-10-16", "bad") == b"not a picture"


async def test_an_unchecked_priority_sighting_alerts_but_waits_for_review(hass, watch):
    # Luna named, but no second model could check it: still alert, don't count it yet.
    before = state(hass, "sensor.luna_last_seen").state
    watch["ai"].say(FIRST, "Luna|high|blotchy|white|")  # every second opinion fails
    await trigger(hass, "yard")
    assert any("Luna" in m["title"] for m in watch["sent"])  # the alert still goes out
    assert state(hass, "sensor.luna_last_seen").state == before  # not counted
    queue = state(hass, "sensor.neighborhood_watch_to_review").attributes["items"]
    (item,) = [i for i in queue if i["animal"] == "Luna"]
    # Confirmed with ✓ the next day, it counts.
    await hass.services.async_call(DOMAIN, "correct", {"sighting_id": item["id"], "answer": "right"}, blocking=True)
    await hass.async_block_till_done()
    assert state(hass, "sensor.luna_last_seen").state != before


async def test_undo_last_answer_puts_it_back(hass, watch):
    before = state(hass, "sensor.milo_last_seen").state
    watch["ai"].say(FIRST, "Raccoon|high|na|na|")
    watch["ai"].say(SECOND, "Raccoon|high|na|na|")
    await trigger(hass, "yard")
    queue = state(hass, "sensor.neighborhood_watch_to_review").attributes["items"]
    sid = queue[0]["id"]
    # Answered wrongly: it was "Milo".
    await hass.services.async_call(DOMAIN, "correct", {"sighting_id": sid, "answer": "Milo"}, blocking=True)
    await hass.async_block_till_done()
    assert state(hass, "sensor.milo_last_seen").state != before
    review = state(hass, "sensor.neighborhood_watch_to_review")
    assert sid not in [i["id"] for i in review.attributes["items"]]
    assert review.attributes["last_answer"]["id"] == sid
    result = await hass.services.async_call(DOMAIN, "undo_last_answer", {}, blocking=True, return_response=True)
    await hass.async_block_till_done()
    assert result["undone"] == sid
    assert state(hass, "sensor.milo_last_seen").state == before  # Milo's tracking is back
    review = state(hass, "sensor.neighborhood_watch_to_review")
    assert sid in [i["id"] for i in review.attributes["items"]]  # back in To review
    assert review.attributes["last_answer"] is None


async def test_unknown_cats_keep_their_coat(hass, watch):
    """An animal the AI can't name is tracked with the coat it described, for the card to draw."""
    watch["ai"].say(FIRST, "Unknown Cat|medium|striped|grey|orange tabby with a white chest")
    watch["ai"].say(SECOND, "Unknown Cat|medium|striped|grey|orange tabby with a white chest")
    await trigger(hass, "garage")
    attrs = state(hass, "sensor.neighborhood_watch_wildlife").attributes
    assert "Unknown Cat" not in attrs["kinds"]
    seen = attrs["unknown"]["Unknown Cat"]
    assert (seen["pattern"], seen["base"]) == ("striped", "grey")
    assert seen["description"].startswith("orange tabby")
    assert seen["where"] and seen["last_seen"]


async def test_the_models_own_name_is_marked_and_not_scored_against_itself(hass, watch, aioclient_mock):
    await _with_naming_detector(hass, watch, aioclient_mock, "Milo", 0.9, {"Milo": 0.6})
    await trigger(hass, "yard")
    w = watch["entry"].runtime_data
    assert w.detector_week() == []  # the detector isn't scored on its own answer
    await hass.async_block_till_done()
    (record,) = list(w.dataset_root.rglob("*.json"))
    assert json.loads(record.read_text())["named_by"] == "local"  # training won't learn from it


async def test_right_after_wrong_puts_the_sighting_back(hass, watch):
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    sid = watch["events"][0].data["sighting_id"]
    w = watch["entry"].runtime_data
    milo = w.animal_by_name("Milo")
    for answer in ("wrong", "right"):
        await hass.services.async_call(DOMAIN, "correct", {"sighting_id": sid, "answer": answer}, blocking=True)
    row = w.find_sighting(sid, None)
    assert (row["user"], row["wrong"], row["confidence"]) == ("right", False, "confirmed")
    assert w.counted_sightings(milo)[-1]["id"] == sid and w.last_seen(milo) is not None


async def test_a_renamed_animal_keeps_its_sightings(hass, watch):
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    w = watch["entry"].runtime_data
    milo = w.animal_by_name("Milo")
    row = w.sightings()[-1]
    row["animal"] = "Shadow"  # as if recorded under the name it had before
    w.animal_state(milo)["name"] = "Shadow"
    await w._follow_renames()
    assert row["animal"] == "Milo" and w.animal_state(milo)["name"] == "Milo"
    assert w.counted_sightings(milo)[-1] is row


def test_saved_records_survive_an_interrupted_rewrite_and_a_rename(tmp_path):
    from custom_components.neighborhood_watch import dataset

    day = tmp_path / "2026-11-01"
    day.mkdir()
    (day / "a.json").write_text(json.dumps({"id": "a", "label": None, "ai_animal": "Shadow"}) + "\n}\n")  # leftovers
    assert dataset.set_label(tmp_path, "2026-11-01", "a", "Shadow", "right")
    assert json.loads((day / "a.json").read_text()) == {"id": "a", "label": "Shadow", "ai_animal": "Shadow", "labelled_by": "right"}
    assert dataset.rename_labels(tmp_path, {"Shadow": "Milo"}) == 1
    assert json.loads((day / "a.json").read_text())["label"] == "Milo"
    assert not list(day.glob("*.tmp"))


def test_photos_are_saved_full_size_only_when_asked(tmp_path):
    from io import BytesIO

    from PIL import Image as PILImage

    from custom_components.neighborhood_watch import dataset

    buffer = BytesIO()
    PILImage.new("RGB", (2560, 1440), "gray").save(buffer, "JPEG")
    dataset.save_sample(tmp_path, "d", "small", buffer.getvalue(), {"id": "small"})
    dataset.save_sample(tmp_path, "d", "full", buffer.getvalue(), {"id": "full"}, True)
    with PILImage.open(tmp_path / "d" / "small.jpg") as small, PILImage.open(tmp_path / "d" / "full.jpg") as full:
        assert small.size == (1280, 720) and full.size == (2560, 1440)


async def test_marking_the_animal_saves_the_box_with_the_photo(hass, watch):
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    await hass.async_block_till_done()
    sid = watch["events"][0].data["sighting_id"]
    w = watch["entry"].runtime_data
    result = await hass.services.async_call(
        DOMAIN, "mark_animal", {"sighting_id": sid, "box": [0.6, 0.7, 0.2, 0.3]}, blocking=True, return_response=True
    )
    assert result == {"marked": sid, "box": [0.2, 0.3, 0.6, 0.7]}  # corners put in order
    (record,) = list(w.dataset_root.rglob("*.json"))
    assert json.loads(record.read_text())["user_box"] == [0.2, 0.3, 0.6, 0.7]
    row = w.find_sighting(sid, None)
    from custom_components.neighborhood_watch import dataset

    assert dataset.read_crop(w.dataset_root, row["day"], sid)  # the zoomed-in photo is cut around it
    # A slip (no area) and an unknown sighting save nothing; no box takes the mark away.
    for data in ({"sighting_id": sid, "box": [0.5, 0.5, 0.5, 0.5]}, {"sighting_id": "nope", "box": [0, 0, 1, 1]}):
        assert (await hass.services.async_call(DOMAIN, "mark_animal", data, blocking=True, return_response=True)) == {"marked": None}
    await hass.services.async_call(DOMAIN, "mark_animal", {"sighting_id": sid}, blocking=True)
    assert "user_box" not in json.loads(record.read_text())


async def test_a_nothing_the_detector_disagrees_with_waits_in_to_review(hass, watch, aioclient_mock):
    await _with_detector(hass, watch, "shadow", aioclient_mock, animal=0.6)
    watch["ai"].say(FIRST, "Nothing|high|na|na|")
    await trigger(hass, "yard")
    await hass.async_block_till_done()
    w = watch["entry"].runtime_data
    (item,) = hass.states.get("sensor.neighborhood_watch_to_review").attributes["items"]
    assert (item["animal"], item["disagree"]) == ("Nothing", True)
    # "Right": it really is empty, a confirmed empty photo for training; it leaves the list.
    await hass.services.async_call(DOMAIN, "correct", {"sighting_id": item["id"], "answer": "right"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.neighborhood_watch_to_review").attributes["items"] == []
    (record,) = list(w.dataset_root.rglob("*.json"))
    meta = json.loads(record.read_text())
    assert (meta["label"], meta["labelled_by"]) == ("Nothing", "right")


async def test_a_nothing_the_detector_agrees_with_is_not_reviewed(hass, watch, aioclient_mock):
    await _with_detector(hass, watch, "shadow", aioclient_mock, animal=0.1)
    watch["ai"].say(FIRST, "Nothing|high|na|na|")
    await trigger(hass, "yard")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.neighborhood_watch_to_review").attributes["items"] == []


async def test_a_wrong_sighting_gives_the_photo_back_to_the_last_real_one(hass, watch, freezer):
    w = watch["entry"].runtime_data
    milo = w.animal_by_name("Milo")
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    await hass.async_block_till_done()
    first = watch["events"][0].data["sighting_id"]
    await hass.services.async_call(DOMAIN, "correct", {"sighting_id": first, "answer": "right"}, blocking=True)
    real_at = w.animal_state(milo)["photo_at"]
    freezer.tick(timedelta(hours=2))
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    await hass.async_block_till_done()
    second = watch["events"][-1].data["sighting_id"]
    assert second != first and w.animal_state(milo)["photo_at"] != real_at
    # Taken away: the photo is the earlier, real one again (even with no ".prev" file left).
    w.photo_path(milo).with_name(w.photo_path(milo).stem + ".prev" + w.photo_path(milo).suffix).unlink(missing_ok=True)
    await hass.services.async_call(DOMAIN, "correct", {"sighting_id": second, "answer": "wrong"}, blocking=True)
    assert w.animal_state(milo)["photo_at"] == real_at and w.photo_path(milo).exists()
    # Nothing counted any more: the newest photo a person confirmed, straight from the saved photos.
    w.sightings().clear()
    w.animal_state(milo)["photo_at"] = None
    await w._fill_missing_photos()
    assert w.animal_state(milo)["photo_at"] and w.photo_path(milo).exists()


def test_the_newest_confirmed_photo_prefers_camera_days_over_added_folders(tmp_path):
    from custom_components.neighborhood_watch import dataset

    def put(folder, sid, label, by, time):
        (tmp_path / folder).mkdir(exist_ok=True)
        (tmp_path / folder / f"{sid}.jpg").write_bytes(b"jpg")
        (tmp_path / folder / f"{sid}.json").write_text(json.dumps({"id": sid, "label": label, "labelled_by": by, "time": time}))

    put("references", "r1", "Milo", "corrected", "2026-10-01T00:00:00+00:00")
    put("2026-10-10", "a", "Milo", "right", "2026-10-10T01:00:00+00:00")
    put("2026-10-10", "b", "Milo", "right", "2026-10-10T05:00:00+00:00")
    put("2026-10-12", "c", "Milo", None, "2026-10-12T05:00:00+00:00")  # nobody confirmed it
    put("references", "r2", "Luna", "corrected", "2026-10-01T00:00:00+00:00")
    found = dataset.latest_confirmed(tmp_path, {"Milo", "Luna", "Nobody"})
    assert found == {"Milo": ("2026-10-10", "b", "2026-10-10T05:00:00+00:00"), "Luna": ("references", "r2", "2026-10-01T00:00:00+00:00")}


async def test_a_photo_that_cant_be_saved_is_kept_and_saved_when_the_folder_is_back(hass, watch, caplog):
    from custom_components.neighborhood_watch import dataset

    real = dataset.save_sample
    down = {"on": True}

    def flaky(*args, **kwargs):
        if down["on"]:
            raise OSError("the share is away")
        return real(*args, **kwargs)

    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    with patch.object(dataset, "save_sample", flaky):
        await trigger(hass, "yard")
        await hass.async_block_till_done()
        w = watch["entry"].runtime_data
        assert not list(w.dataset_root.rglob("*.jpg")) and len(w._unsaved) == 1
        assert caplog.text.count("Saved photos can't be written") == 1  # said once, at warning level
        down["on"] = False
        await w._flush_unsaved()
    assert not w._unsaved
    (photo,) = list(w.dataset_root.rglob("*.jpg"))
    assert photo.with_suffix(".json").exists()


async def test_a_correction_leaves_no_trace_of_the_first_name_and_undo_brings_it_back(hass, watch):
    before = state(hass, "sensor.milo_last_seen").state
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    watch["ai"].say(SECOND, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    engine = watch["entry"].runtime_data
    engine.build_summary()
    sid = engine.sightings()[-1]["id"]
    assert "Milo" in engine.data["summary"]["text"]
    await hass.services.async_call(DOMAIN, "correct", {"sighting_id": sid, "answer": "Raccoon"}, blocking=True)
    await hass.async_block_till_done()
    cam = engine.camera_state("yard")
    assert cam["last"]["animal"] == engine.data["last_sighting"]["animal"] == "Raccoon"
    assert "milo" not in str([cam, engine.data["last_sighting"], engine.data["summary"]]).lower()
    assert state(hass, "sensor.milo_last_seen").state == before
    assert engine.animal_state(engine.animal_by_name("Milo")).get("on_camera_until") is None
    await hass.services.async_call(DOMAIN, "undo_last_answer", {}, blocking=True, return_response=True)
    await hass.async_block_till_done()
    assert cam["last"]["animal"] == "Milo" and "Milo" in engine.data["summary"]["text"]


@pytest.mark.parametrize("answer", ["unsure", "Milo"])
async def test_reviewing_a_confirmed_sighting_takes_the_confirmation_back(hass, watch, answer):
    watch["ai"].say(FIRST, "Luna|high|blotchy|white|")
    watch["ai"].say(SECOND, "Luna|high|blotchy|white|")
    await trigger(hass, "yard")
    assert state(hass, "binary_sensor.luna_confirmed_on_camera").state == "on"
    sid = watch["entry"].runtime_data.sightings()[-1]["id"]
    await hass.services.async_call(DOMAIN, "correct", {"sighting_id": sid, "answer": answer}, blocking=True)
    await hass.async_block_till_done()
    assert state(hass, "binary_sensor.luna_confirmed_on_camera").state == "off"
    assert state(hass, "binary_sensor.luna_confirmed_today").state == "off"
    assert state(hass, "sensor.luna_last_confirmed").state == "unknown"
    await hass.services.async_call(DOMAIN, "undo_last_answer", {}, blocking=True, return_response=True)
    await hass.async_block_till_done()
    assert state(hass, "sensor.luna_last_confirmed").state != "unknown"


async def test_a_drawn_box_gives_the_crop_a_new_address_and_closes_in(hass, watch, hass_client_no_auth, hass_ws_client):
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    watch["ai"].say(SECOND, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    sid = watch["entry"].runtime_data.sightings()[-1]["id"]
    assert "photo_v" in state(hass, "sensor.milo_last_seen").attributes
    assert state(hass, "sensor.milo_last_seen").attributes["photo_v"] is None
    await hass.services.async_call(DOMAIN, "mark_animal", {"sighting_id": sid, "box": [0.1, 0.5, 0.4, 0.9]}, blocking=True)
    await hass.async_block_till_done()
    version = state(hass, "sensor.milo_last_seen").attributes["photo_v"]
    assert version and state(hass, "sensor.milo_last_seen").attributes["photo_id"] == sid
    assert await async_setup_component(hass, "auth", {})
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "auth/sign_path", "path": f"/api/neighborhood_watch/frame/{sid}/crop?v={version}"})
    answer = await ws.receive_json()
    assert answer.get("success"), answer
    signed = answer["result"]["path"]
    response = await (await hass_client_no_auth()).get(signed)
    assert response.status == 200


async def test_the_activity_list_groups_checks_into_visits(hass, watch, freezer, hass_ws_client):
    engine = watch["entry"].runtime_data
    for minutes in (0, 4, 40):
        freezer.move_to(NIGHT + timedelta(minutes=minutes))
        watch["ai"].say(FIRST, "Milo|high|uniform|black|")
        watch["ai"].say(SECOND, "Milo|high|uniform|black|")
        await trigger(hass, "yard")
    freezer.move_to(NIGHT)  # the test's sign-in token is still good then
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "neighborhood_watch/activity"})
    visits = (await ws.receive_json())["result"]["visits"]
    assert [(v["animal"], v["checks"], v["status"]) for v in visits] == [("Milo", 1, "unreviewed"), ("Milo", 2, "unreviewed")]
    first = visits[1]
    assert first["start"] < first["end"] and len(first["photos"]) == 2 and first["where"]
    # One photo answered as something else: it leaves that visit for its own.
    sid = first["photos"][1]["id"]
    await engine.async_correct(sid, None, "Raccoon")
    now = engine.activity()
    assert sorted((v["animal"], v["checks"], v["status"]) for v in now) == [
        ("Milo", 1, "unreviewed"), ("Milo", 1, "unreviewed"), ("Raccoon", 1, "reviewed")]


def test_activity_lists_people_and_cars_but_not_empty_checks_or_rejected_names():
    from custom_components.neighborhood_watch import logic

    def row(minute, animal, **more):
        return {"time": f"2026-01-02T22:{minute:02d}:00+00:00", "camera": "yard", "where": "Yard",
                "animal": animal, "confidence": "high", "counted": True, **more}

    rows = [
        row(0, "Nothing"), row(1, "Nothing", seen=["person"]), row(2, "Nothing", empty_reason="Car", user="corrected"),
        row(3, "Milo", wrong=True), row(4, "Bug"), row(5, "Milo", scan="x"), row(6, "No answer"),
        row(7, "Luna", confidence="low", counted=False),
        row(8, "Nothing", seen=["person"], user="corrected"),  # you said nothing was there
    ]
    found = logic.activity(rows, datetime.fromisoformat("2026-01-01T00:00:00+00:00"))
    assert [(v["animal"], v["status"]) for v in found] == [("Luna", "possible"), ("Car", "reviewed"), ("Person", "unreviewed")]
    assert logic.activity(rows, datetime.fromisoformat("2026-01-03T00:00:00+00:00")) == []


async def test_card_pictures_are_small_and_kept_ready_and_full_is_on_request(hass, watch, hass_client):
    assert await async_setup_component(hass, "http", {})
    watch["ai"].say(FIRST, "Milo|high|uniform|black|")
    await trigger(hass, "yard")
    await hass.async_block_till_done(wait_background_tasks=True)
    engine = watch["entry"].runtime_data
    row = engine.sightings()[-1]
    path = engine.dataset_root / row["day"] / f"{row['id']}.jpg"
    out = BytesIO()
    Picture.new("RGB", (3840, 2160), "gray").save(out, "JPEG")
    await hass.async_add_executor_job(path.write_bytes, out.getvalue())
    engine._pictures.clear()
    sizes = {}
    for variant in ("crop", "", "full"):
        picture = await engine.async_picture(row["day"], row["id"], variant)
        sizes[variant] = Picture.open(BytesIO(picture)).size
    assert max(sizes["crop"]) <= 640 and max(sizes[""]) == 1280 and sizes["full"] == (3840, 2160)
    assert [key[2] for key in engine._pictures] == ["crop", ""]  # full photos aren't held
