"""People and vehicles in the vision service's training and detector, with made-up photos and
stand-ins for the models."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import types

import numpy as np
from PIL import Image

VISION = Path(__file__).parent.parent / "vision"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"nw_{name}", VISION / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


train = _load("train")
if "openvino" not in sys.modules:  # the detector only needs it to run a real model
    sys.modules["openvino"] = types.SimpleNamespace(Core=object)
detector = _load("detector")


def _sample(tmp_path: Path, sid: str, animal: bool, **meta):
    jpg = tmp_path / f"{sid}.jpg"
    Image.new("RGB", (1000, 1000), "gray").save(jpg)
    return train.Sample(sid, jpg, meta, "2026-01-01T00:00:00", "2026-01-01", animal, "confirmed",
                        name="Pepper" if animal else "")


class _Tensor(list):
    def tolist(self):
        return list(self)


def _teacher(monkeypatch, found):
    """A stand-in for the COCO model: found = {photo id: [(box, coco class)]}."""

    class Yolo:
        def __init__(self, _weights):
            pass

        def predict(self, path, **_kw):
            rows = found.get(Path(path).stem, [])
            boxes = types.SimpleNamespace(xyxy=_Tensor([list(b) for b, _c in rows]),
                                          cls=_Tensor([c for _b, c in rows]))
            return [types.SimpleNamespace(boxes=boxes)]

    monkeypatch.setitem(sys.modules, "ultralytics", types.SimpleNamespace(YOLO=Yolo))


def test_people_and_vehicles_are_boxed_and_a_drawn_box_comes_first(tmp_path, monkeypatch):
    person = _sample(tmp_path, "a", False, empty_reason="Person", user_box=[0.1, 0.1, 0.3, 0.6])
    street = _sample(tmp_path, "b", False)
    cat = _sample(tmp_path, "c", True)
    cat.boxes, cat.main = [[100, 100, 200, 200, 0.9]], 0
    _teacher(monkeypatch, {
        "a": [([102, 102, 298, 590], 0), ([500, 500, 700, 600], 2)],  # the same person, and a car
        "b": [([10, 10, 300, 200], 7)],  # a truck is a vehicle
        "c": [([101, 101, 199, 199], 0), ([600, 100, 700, 400], 0)],  # "a person" over the cat
    })
    train.other_boxes([person, street, cat], tmp_path, 1280, "cpu", lambda **_k: None)
    assert [b[4] for b in person.others] == ["person", "vehicle"]
    assert [round(v) for v in person.others[0][:4]] == [100, 100, 300, 600]
    assert street.others == [[10, 10, 300, 200, "vehicle"]]
    assert cat.others == [[600, 100, 700, 400, "person"]]
    # Cached: the next round doesn't ask the teacher again.
    _teacher(monkeypatch, {})
    train.other_boxes([street], tmp_path, 1280, "cpu", lambda **_k: None)
    assert street.others == [[10, 10, 300, 200, "vehicle"]]


def test_a_kind_becomes_a_class_only_with_enough_photos(tmp_path):
    many = [_sample(tmp_path, f"p{i}", False) for i in range(train.MIN_PER_NAME)]
    for s in many:
        s.others = [[0, 0, 100, 100, "person"]]
    few = _sample(tmp_path, "v", False)
    few.others = [[0, 0, 100, 100, "vehicle"]]
    assert train.pick_others([*many, few]) == ["person"]


def test_labels_hold_people_only_when_they_are_a_class(tmp_path):
    cat = _sample(tmp_path, "c", True)
    cat.boxes, cat.main = [[100, 100, 200, 200, 0.9]], 0
    cat.others = [[500, 500, 700, 900, "person"], [0, 0, 100, 100, "vehicle"]]
    names = ["Pepper", "animal", "person"]
    lines = train.label_lines(cat, names, (0, 0, 1000, 1000))
    assert [line.split()[0] for line in lines] == ["0", "2"]
    assert lines[1] == "2 0.600000 0.700000 0.200000 0.400000"
    assert [line.split()[0] for line in train.label_lines(cat, names[:2], (0, 0, 1000, 1000))] == ["0"]


def test_an_answered_person_nobody_could_box_is_not_taught_as_nothing(tmp_path):
    s = _sample(tmp_path, "a", False, empty_reason="Person")
    assert train.unfound(s, ["animal", "person"])
    assert not train.unfound(s, ["animal"])
    s.others = [[0, 0, 10, 10, "person"]]
    assert not train.unfound(s, ["animal", "person"])


def test_the_dataset_labels_a_photo_with_no_animal_but_a_person(tmp_path):
    person = _sample(tmp_path, "a", False, empty_reason="Person")
    person.others = [[100, 100, 300, 600, "person"]]
    empty = _sample(tmp_path, "b", False)
    cat = _sample(tmp_path, "c", True)
    cat.boxes, cat.main = [[100, 100, 200, 200, 0.9]], 0
    _yaml, _n = train.build_yolo_dataset([person, empty, cat], tmp_path / "data", ["Pepper", "animal", "person"])
    labels = {p.stem: p.read_text() for p in (tmp_path / "data" / "labels").rglob("*.txt")}
    assert labels["a"].startswith("2 ")
    assert labels["b"] == ""


def test_people_found_are_counted_apart_from_animals(tmp_path):
    with_person = _sample(tmp_path, "a", False, empty_reason="Person")
    nothing = _sample(tmp_path, "b", False)
    found = [[{"label": "person", "confidence": 0.8}], [{"label": "person", "confidence": 0.5}]]
    score = train.others_score(found, [with_person, nothing], ["person"], 0.2)
    assert score == {"person": {"photos": 1, "found": 1, "extra": 1}}
    assert train.animals_only(found) == [[], []]


def _named_detector(labels, rows):
    """A Detector whose model "sees" rows: (box, one score per class)."""
    d = detector.Detector.__new__(detector.Detector)
    d.labels, d.named, d.min_conf = dict(enumerate(labels)), True, 0.1
    d.tiles = lambda w, h: []

    def candidates(img, dx=0, dy=0):
        every = np.array([r[1] for r in rows], dtype=float)
        cls, conf = d.classify(every)
        return np.array([r[0] for r in rows], dtype=float), conf, cls, every

    d.candidates = candidates
    return d


def test_a_person_is_not_an_animal_and_an_animal_keeps_its_name():
    d = _named_detector(["Pepper", "animal", "person", "vehicle"], [
        ([0, 0, 100, 300], [0.15, 0.1, 0.9, 0.0]),  # a person (a little animal-like)
        ([400, 400, 500, 500], [0.4, 0.3, 0.05, 0.0]),  # a cat
        ([600, 0, 900, 200], [0.0, 0.0, 0.0, 0.7]),  # a car
    ])
    found = d.detect(Image.new("RGB", (1000, 1000)))
    by = {f["label"]: f for f in found}
    assert sorted(f["label"] for f in found) == ["animal", "person", "vehicle"]
    assert by["person"]["confidence"] == 0.9 and "name" not in by["person"]
    assert by["animal"]["name"] == "Pepper" and by["animal"]["confidence"] == 0.7
    assert set(by["animal"]["names"]) == {"Pepper", "animal"}


def test_a_model_without_those_classes_works_as_before():
    d = _named_detector(["Pepper", "animal"], [([0, 0, 100, 100], [0.4, 0.3])])
    [found] = d.detect(Image.new("RGB", (1000, 1000)))
    assert (found["label"], found["name"], found["confidence"], found["name_confidence"]) == ("animal", "Pepper", 0.7, 0.4)


def test_the_clear_line_stops_above_any_photo_that_had_an_animal(tmp_path):
    def found(score, animal=0.0):
        rows = [{"label": "person", "confidence": score}]
        return rows + ([{"label": "animal", "confidence": animal}] if animal else [])

    empties = [_sample(tmp_path, f"e{i}", False) for i in range(train.SURE_MIN_COUNT)]
    scores = [found(0.8 + i / 1000) for i in range(len(empties))]
    line = train.clear_lines(scores, empties, ["person"], 0.2)["person"]
    assert 0.8 <= line <= 0.801
    # A cat the model took for a person, scored among them: too few photos are left above it.
    cat = _sample(tmp_path, "c", True)
    assert train.clear_lines([*scores, found(0.807)], [*empties, cat], ["person"], 0.2) == {}
    # Scored below them, or with the animal found too, it doesn't matter.
    assert train.clear_lines([*scores, found(0.6)], [*empties, cat], ["person"], 0.2)["person"] == line
    assert train.clear_lines([*scores, found(0.99, animal=0.5)], [*empties, cat], ["person"], 0.2)["person"] == line
    assert train.clear_lines(scores[:-1], empties[:-1], ["person"], 0.2) == {}


def test_a_nothing_the_model_decided_itself_is_not_proof_of_an_empty_photo(tmp_path):
    s = _sample(tmp_path, "a", False, ai_confidence="high")
    s.trust = "ai"
    assert s.empty_ok
    s.meta["named_by"] = "local"
    assert not s.empty_ok


def test_unknown_animals_are_never_a_name_and_never_trained_on(tmp_path):
    unknown = [_sample(tmp_path, f"u{i}", True) for i in range(train.MIN_PER_NAME)]
    for s in unknown:
        s.name, s.boxes, s.main, s.solid = "Unknown Cat", [[10, 10, 90, 90, 0.9]], 0, True
    named = _sample(tmp_path, "c", True)
    named.boxes, named.solid = [[10, 10, 90, 90, 0.9]], True
    assert all(s.unknown for s in unknown) and not named.unknown
    assert train.pick_names([*unknown, named]) == ["animal"]


def test_rarer_names_are_shown_to_training_more_often(tmp_path):
    def cats(name, count):
        made = [_sample(tmp_path, f"{name}{i}", True) for i in range(count)]
        for s in made:
            s.name, s.boxes, s.main = name, [[100, 100, 200, 200, 0.9]], 0
        return made

    common, rare, speck = cats("Pepper", 40), cats("Luna", 10), cats("Milo", 2)
    names = ["Pepper", "Luna", "Milo", "animal"]
    extra, factors = train.balance([*common, *rare, *speck], names)
    assert factors == {"Pepper": 1.0, "Luna": 2.0, "Milo": 3.0}
    assert not any(s.id in extra for s in common) and sum(extra[s.id] for s in rare) == 10
    train.build_yolo_dataset([*common, *rare], tmp_path / "data", names)
    stems = [p.stem for p in (tmp_path / "data" / "images" / "train").glob("*.jpg")]
    val = [p.stem for p in (tmp_path / "data" / "images" / "val").glob("*.jpg")]
    assert any("_r1" in x for x in stems if x.startswith("Luna"))
    assert not any("_r" in x for x in val)  # what picks the best epoch is never repeated


def _seen(score, box=(100, 100, 200, 200)):
    return {"size": [1000, 1000], "boxes": [{"label": "animal", "confidence": score, "box": list(box)}]}


def test_only_a_solid_box_teaches_an_animal(tmp_path):
    strong = _sample(tmp_path, "strong", True, detector=_seen(0.8))
    weak = _sample(tmp_path, "weak", True, detector=_seen(0.2))
    rough = _sample(tmp_path, "rough", True, ai_box=[0.1, 0.1, 0.2, 0.2])  # only where the AI said
    drawn = _sample(tmp_path, "drawn", True, detector=_seen(0.2), user_box=[0.5, 0.5, 0.7, 0.7])
    # A strong box elsewhere doesn't make up for a weak one where the AI saw the animal.
    elsewhere = _sample(tmp_path, "elsewhere", True, ai_box=[0.1, 0.1, 0.2, 0.2], detector={
        "size": [1000, 1000],
        "boxes": [*_seen(0.2)["boxes"], *_seen(0.9, (700, 700, 800, 800))["boxes"]],
    })
    for s in (strong, weak, rough, drawn, elsewhere):
        train.place_animal(s, [], 1000, 1000)
    assert [s.solid for s in (strong, weak, rough, drawn, elsewhere)] == [True, False, False, True, False]
    assert not rough.boxes  # nothing is invented for it
    assert [train.needs_box(s) for s in (strong, weak, rough, drawn)] == [False, True, True, False]
    weak.meta["box_skip"] = True
    rough.name = "Unknown Cat"
    assert not train.needs_box(weak) and not train.needs_box(rough)


def test_the_list_of_photos_waiting_for_a_box(tmp_path):
    day = tmp_path / "photos" / "2026-01-01"
    day.mkdir(parents=True)

    def photo(sid, time, **meta):
        Image.new("RGB", (1000, 1000), "gray").save(day / f"{sid}.jpg")
        record = {"id": sid, "time": time, "label": "Pepper", "labelled_by": "right", **meta}
        (day / f"{sid}.json").write_text(json.dumps(record))

    photo("old", "2026-01-01T01:00:00")
    photo("new", "2026-01-01T02:00:00", detector=_seen(0.2))
    photo("taught", "2026-01-01T03:00:00")  # the teacher boxed it at the last round
    photo("unanswered", "2026-01-01T04:00:00", label=None, labelled_by=None, ai_animal="Pepper")
    photo("empty", "2026-01-01T05:00:00", label="Nothing")
    (tmp_path / "work" / "train").mkdir(parents=True)
    cache = {"taught": {"boxes": [[100, 100, 300, 300, 0.7]]}}
    (tmp_path / "work" / "train" / "labels-cache.json").write_text(json.dumps(cache))
    sizes: dict = {}
    listed = train.waiting_for_box(tmp_path / "photos", tmp_path / "work", sizes)
    assert [s.id for s in listed] == ["new", "old"]
    assert sizes["old"] == (1000, 1000)


def test_photos_that_fooled_it_are_trained_on_first_and_where_it_saw_something(tmp_path):
    def empty(sid, hour, **meta):
        s = _sample(tmp_path, sid, False, **meta)
        s.time = f"2026-01-01T{hour:02d}:00:00"  # each a visit of its own
        return s

    fooled = [empty(f"fooled{i}", i, detector=_seen(0.5, (800, 800, 860, 860))) for i in range(3)]
    plain = [empty(f"plain{i}", i + 3) for i in range(12)]
    assert train.fooled_boxes(fooled[0], 1000, 1000) and not train.fooled_boxes(plain[0], 1000, 1000)
    unsure = empty("unsure", 20, detector=_seen(0.5))
    unsure.trust = "ai"
    assert not train.fooled_boxes(unsure, 1000, 1000)  # nobody said it was empty
    train.build_yolo_dataset([*fooled, *plain], tmp_path / "data", ["animal"], imgsz=400)
    stems = [p.stem for p in (tmp_path / "data" / "images" / "train").glob("*.jpg")]
    val = [p.stem for p in (tmp_path / "data" / "images" / "val").glob("*.jpg")]
    assert not any(x.startswith("fooled") for x in val)
    for i in range(3):
        assert f"fooled{i}" in stems and f"fooled{i}_r1" in stems and f"fooled{i}_t0" in stems
        (tile,) = [p for p in (tmp_path / "data" / "labels" / "train").glob(f"fooled{i}_t*.txt")]
        assert tile.read_text() == ""  # background: no boxes


def test_a_box_where_the_detector_keeps_seeing_things_that_arent_there_is_not_trusted(tmp_path):
    spot = (800, 800, 860, 860)

    def empty(sid, hour, camera="yard"):
        s = _sample(tmp_path, sid, False, detector=_seen(0.5, spot), camera=camera)
        s.time = f"2026-01-01T{hour:02d}:00:00"
        return s

    emptied = [empty(f"e{i}", i) for i in range(train.SPOT_VISITS)]
    spots = train.false_spots([*emptied, empty("elsewhere", 9, "garage")])
    assert list(spots) == ["yard"] and len(spots["yard"]) == 1  # three visits there; one is not enough
    # Two photos from one visit are one visit.
    assert train.false_spots([empty("a", 1), empty("b", 1), empty("c", 1)]) == {}

    def animal(sid, **meta):
        s = _sample(tmp_path, sid, True, camera="yard", **meta)
        train.place_animal(s, [], 1000, 1000, spots)
        return s

    there = animal("there", detector=_seen(0.8, spot))
    assert not there.solid and there.why == "spot" and train.needs_box(there)
    mine = animal("mine", detector=_seen(0.8, spot), user_box=[0.8, 0.8, 0.86, 0.86])
    assert mine.solid and mine.why == ""  # you drew it: it counts there
    elsewhere = animal("elsewhere", detector=_seen(0.8, (100, 100, 300, 300)))
    assert elsewhere.solid


def test_the_served_model_boxes_photos_it_names_as_you_did(tmp_path, monkeypatch):
    (tmp_path / "train").mkdir()
    agrees, differs, weak, drawn, taken = (_sample(tmp_path, n, True) for n in ("agrees", "differs", "weak", "drawn", "taken"))
    drawn.meta["user_box"] = [0.1, 0.1, 0.2, 0.2]
    # It scored low when the photo was taken; the AI pointed somewhere else.
    agrees.meta.update(detector=_seen(0.2), ai_box=[0.8, 0.8, 0.9, 0.9])
    spot = (800, 800, 860, 860)
    empties = []
    for i in range(3):  # seen there on three visits you said were empty
        e = _sample(tmp_path, f"empty{i}", False, detector=_seen(0.5, spot))
        e.time = f"2026-01-01T{i:02d}:00:00"
        empties.append(e)
    everyone = [agrees, differs, weak, drawn, taken, *empties]
    for s in everyone:
        if s.animal:
            train.place_animal(s, [], 1000, 1000, train.false_spots(everyone))
    looked = []

    def run(_dir, photos, _work):
        looked.extend(s.id for s in photos)
        say = {"agrees": ("Pepper", 0.8, (300, 300, 400, 400)), "differs": ("Raccoon", 0.9, (300, 300, 400, 400)),
               "weak": ("Pepper", 0.3, (300, 300, 400, 400)), "taken": ("Pepper", 0.9, spot)}
        return [[{"label": "animal", "name": n, "confidence": c, "box": list(b)}] for n, c, b in (say[s.id] for s in photos)]

    monkeypatch.setattr(train, "run_model", run)
    assert train.own_boxes(everyone, tmp_path / "trained-8", tmp_path, lambda **_k: None) == 1
    assert looked == ["agrees", "differs", "weak", "taken"]  # a drawn box needs no second look
    assert agrees.solid and agrees.boxes[agrees.main][:4] == [300, 300, 400, 400]
    assert not any(s.solid for s in (differs, weak, taken))
    own = json.loads((tmp_path / "train" / "labels-cache.json").read_text())["agrees"]["own"]
    # Answered again as another animal: that box no longer counts.
    agrees.name = "Raccoon"
    train.place_animal(agrees, [], 1000, 1000, {}, own)
    assert not agrees.solid


def test_names_keep_their_places_in_the_model():
    assert train.keep_places(["B", "A", "C", "animal"], ["A", "B", "animal"]) == ["A", "B", "animal", "C"]
    assert train.keep_places(["A", "animal"], ["Gone", "animal", "A"]) == ["animal", "A"]
    assert train.keep_places(["A", "animal"], []) == ["A", "animal"]
