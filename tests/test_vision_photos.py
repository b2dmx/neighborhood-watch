"""The Photos tool of the vision service (vision/photos.py), tested without the service."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from PIL import Image
import pytest

from custom_components.neighborhood_watch.const import EMPTY_REASONS, UNKNOWN_CHOICES

_spec = importlib.util.spec_from_file_location("nw_photos", Path(__file__).parent.parent / "vision" / "photos.py")
photos = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(photos)


def _photo(root: Path, day: str, sid: str, **meta) -> None:
    (root / day).mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (800, 600), "gray").save(root / day / f"{sid}.jpg")
    (root / day / f"{sid}.json").write_text(json.dumps({"id": sid, **meta}))


def test_the_reasons_match_home_assistants():
    assert photos.EMPTY_REASONS == EMPTY_REASONS
    assert photos.UNKNOWN_CHOICES == UNKNOWN_CHOICES


def test_names_count_answered_photos_and_boxes(tmp_path):
    _photo(tmp_path, "d1", "a", label="Pepper", labelled_by="right", time="2026-11-01T00:00:00", user_box=[0.1, 0.1, 0.5, 0.5])
    _photo(tmp_path, "d1", "b", label="Pepper", labelled_by="corrected", time="2026-11-02T00:00:00")
    _photo(tmp_path, "d1", "c", label="Nothing", labelled_by="right", empty_reason="Person", time="2026-11-03T00:00:00")
    _photo(tmp_path, "d1", "d", ai_animal="Raccoon", time="2026-11-04T00:00:00")  # nobody answered
    lib = photos.Photos(tmp_path, tmp_path / "t")
    assert lib.names({"b"}) == [{"name": "Pepper", "answered": 2, "boxed": 1, "need": 1}]
    assert [r["id"] for r in lib.page("pepper")["items"]] == ["b", "a"]  # newest first
    assert [r["id"] for r in lib.page(need_box=True, need={"b"})["items"]] == ["b"]
    assert [r["need"] for r in lib.page("pepper", need={"b"})["items"]] == [True, False]
    assert [r["id"] for r in lib.page("(unanswered)")["items"]] == ["d"]


def test_only_plain_names_reach_the_disk(tmp_path):
    _photo(tmp_path, "d1", "a", label="Pepper", labelled_by="right")
    lib = photos.Photos(tmp_path, tmp_path / "t")
    assert lib.jpg("d1", "a") and lib.thumb("d1", "a").is_file()
    for bad in ("..", "a/b", "", "a\\b"):
        assert lib.jpg("d1", bad) is None and lib.jpg(bad, "a") is None


def test_the_inbox_keeps_the_newest_and_only_forgets_what_was_applied(tmp_path):
    inbox = photos.Inbox(tmp_path / "inbox.json")
    first = inbox.add("d1", "a", box=[0.6, 0.7, 0.2, 0.3])
    assert first["box"] == [0.2, 0.3, 0.6, 0.7]  # corners put in order
    named = inbox.add("d1", "a", answer="Pepper")
    assert named["box"] == [0.2, 0.3, 0.6, 0.7] and named["answer"] == "Pepper"  # a name adds to the box
    assert inbox.ack([("a", first["time"] - 1)]) == 0  # an older version was applied: the item stays
    assert len(inbox.pending()) == 1
    assert inbox.ack([("a", named["time"])]) == 1 and inbox.pending() == []
    for bad in (dict(box=[0.5, 0.5, 0.5, 0.5]), dict(), dict(box=[1, 2])):
        with pytest.raises(ValueError):
            inbox.add("d1", "a", **bad)
    with pytest.raises(ValueError):
        inbox.add("..", "a", answer="x")


def test_the_best_photos_of_an_animal_are_big_and_answered(tmp_path):
    def photo(sid, box, label="Pepper", by="right"):
        _photo(tmp_path, "d1", sid, label=label, labelled_by=by, time=f"2026-11-0{sid}T00:00:00", user_box=box)
        image = Image.effect_noise((400, 300), 60).convert("RGB")
        image.save(tmp_path / "d1" / f"{sid}.jpg")

    photo("1", [0.4, 0.4, 0.5, 0.5])
    photo("2", [0.1, 0.1, 0.8, 0.8])
    photo("3", [0.1, 0.1, 0.9, 0.9], label="Milo")
    photo("4", [0.1, 0.1, 0.9, 0.9], by="")  # nobody answered
    lib = photos.Photos(tmp_path, tmp_path / "t")
    found = lib.best("pepper")
    assert [p["id"] for p in found] == ["2", "1"]
    assert found[0]["box"] == [0.1, 0.1, 0.8, 0.8]
    assert lib.cut("d1", "2")[:2] == b"\xff\xd8"
    assert lib.best("nobody") == [] and lib.cut("d1", "9") is None


def test_a_reference_pick_waits_in_the_inbox_with_its_box(tmp_path):
    inbox = photos.Inbox(tmp_path / "inbox.json")
    inbox.add("d1", "a", reference="Pepper", reference_box=[0.1, 0.1, 0.5, 0.5])
    [item] = inbox.pending()
    assert (item["reference"], item["reference_box"]) == ("Pepper", [0.1, 0.1, 0.5, 0.5])
    assert "box" not in item  # the photo's own box is left alone
    with pytest.raises(ValueError):
        inbox.add("d1", "b", reference="Pepper")


def test_the_inbox_takes_cant_box_it_and_a_later_box_wins(tmp_path):
    inbox = photos.Inbox(tmp_path / "inbox.json")
    assert inbox.add("d1", "a", skip_box=True)["skip_box"] is True
    drawn = inbox.add("d1", "a", box=[0.1, 0.1, 0.4, 0.4])
    assert drawn["box"] == [0.1, 0.1, 0.4, 0.4] and "skip_box" not in drawn


def test_the_vision_pages_version_is_the_integrations():
    import re

    root = Path(__file__).parent.parent
    manifest = json.loads((root / "custom_components" / "neighborhood_watch" / "manifest.json").read_text())
    app = (root / "vision" / "app.py").read_text(encoding="utf-8")
    assert re.search(r'^VERSION = "([^"]+)"', app, re.M).group(1) == manifest["version"]
