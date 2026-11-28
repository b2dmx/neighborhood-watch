"""Repeat visitors in the vision service, with made-up photos and stand-in numbers for the
image model."""

from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path
import sys

import numpy as np
import pytest

VISION = Path(__file__).parent.parent / "vision"
sys.path.insert(0, str(VISION))
spec = importlib.util.spec_from_file_location("nw_groups", VISION / "groups.py")
groups = importlib.util.module_from_spec(spec)
spec.loader.exec_module(groups)
sys.path.remove(str(VISION))


def _row(sid: str, name: str, day: int, hour: int = 22, answered: bool = True):
    return {"id": sid, "day": f"2026-01-{day:02d}", "time": f"2026-01-{day:02d}T{hour:02d}:00:00+00:00",
            "camera": "yard", "name": name, "animal": True, "answered": answered}


def _look(which: int, seed: int) -> np.ndarray:
    """One animal's look, a little different every time."""
    v = np.zeros(8)
    v[which] = 1
    return v + np.random.default_rng(seed).normal(0, 0.05, 8)


def _scene(look_of: dict[str, int]):
    rows, vectors = [], {}
    for name, which in look_of.items():
        for day in range(1, 13):
            r = _row(f"{name}{day}", name, day, answered=not name.startswith("Unknown"))
            rows.append(r)
            vectors[r["id"]] = _look(which, len(rows))
    return rows, vectors


def test_an_unknown_that_keeps_coming_back_is_grouped_once_named_animals_stay_apart():
    rows, vectors = _scene({"Pepper": 0, "Luna": 1, "Unknown Cat": 2})
    for day in (3, 4):  # another stray, seen too rarely to be a repeat visitor
        r = _row(f"x{day}", "Unknown Cat", day, hour=1, answered=False)
        rows.append(r)
        vectors[r["id"]] = _look(3, 100 + day)
    result = groups.analyse(rows, lambda r: vectors[r["id"]])
    assert result["proof"]["ok"] and result["proof"]["right"] == result["proof"]["grouped"] >= groups.MIN_GROUPED
    [found] = result["groups"]
    assert (found["kind"], found["visits"], found["days"]) == ("Unknown Cat", 12, 12)
    assert all(p["id"].startswith("Unknown Cat") for p in found["photos"])


def test_no_groups_when_named_animals_look_the_same_to_it():
    rows, vectors = _scene({"Pepper": 0, "Luna": 0, "Unknown Cat": 2})
    result = groups.analyse(rows, lambda r: vectors[r["id"]])
    assert not result["proof"]["ok"] and result["groups"] == []


def test_one_named_animal_proves_nothing():
    rows, vectors = _scene({"Pepper": 0, "Unknown Cat": 2})
    assert not groups.analyse(rows, lambda r: vectors[r["id"]])["proof"]["ok"]
    assert not groups.analyse([], lambda r: None)["proof"]["ok"]


def test_a_burst_of_frames_is_one_visit():
    burst = [dict(_row(f"b{i}", "Pepper", 1), time=f"2026-01-01T22:0{i}:00+00:00") for i in range(5)]
    later = _row("l", "Pepper", 1, hour=23)
    assert [len(v) for v in groups.visits([*burst, later])] == [5, 1]


def test_the_box_is_yours_before_the_detectors_before_the_ais():
    detector = {"size": [200, 100], "boxes": [{"box": [20, 10, 100, 50]}]}
    meta = {"user_box": [0, 0, 0.5, 0.5], "detector": detector, "ai_box": [0.1, 0.1, 0.2, 0.2]}
    assert groups.animal_box(meta) == [0, 0, 0.5, 0.5]
    del meta["user_box"]
    assert groups.animal_box(meta) == [0.1, 0.1, 0.5, 0.5]
    del meta["detector"]
    assert groups.animal_box(meta) == [0.1, 0.1, 0.2, 0.2]


def test_a_whole_run_reads_the_photos_and_writes_the_result(tmp_path):
    from PIL import Image

    dataset, work = tmp_path / "dataset", tmp_path / "work"
    rows, vectors = _scene({"Pepper": 0, "Luna": 1, "Unknown Cat": 2})
    colour = {"Pepper": 40, "Luna": 120, "Unknown Cat": 220}
    for r in rows:
        folder = dataset / r["day"]
        folder.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (200, 200), (colour[r["name"]],) * 3).save(folder / f"{r['id']}.jpg")
        meta = {"time": r["time"], "camera": r["camera"], "ai_animal": r["name"], "ai_box": [0.1, 0.1, 0.9, 0.9]}
        if r["answered"]:
            meta.update(label=r["name"], labelled_by="right")
        (folder / f"{r['id']}.json").write_text(__import__("json").dumps(meta))

    def embed(image):
        grey = image.getpixel((100, 100))[0]
        return _look(0 if grey < 80 else 1 if grey < 170 else 2, 1)

    result = groups.run(work, dataset, embed)
    assert result["proof"]["ok"] and len(result["groups"]) == 1
    assert (work / "groups" / "result.json").is_file()


def test_the_model_is_kept_only_if_it_is_the_expected_file(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"a model")
    with pytest.raises(RuntimeError):
        groups.fetch_model(tmp_path, source.as_uri(), "0" * 64)
    assert list((tmp_path / "groups").iterdir()) == []
    got = groups.fetch_model(tmp_path, source.as_uri(), hashlib.sha256(b"a model").hexdigest())
    assert got.read_bytes() == b"a model"
