"""Teach the detector the owner's cameras: one training round on the labelled photos that
the Home Assistant integration saves (NW_DATASET/<date>/<id>.jpg + <id>.json).

1. Auto-label: every animal photo gets boxes from two teachers, a COCO YOLO11m at 1280 px
   (its animal classes as one class) and the boxes the detector stored with the photo; a box
   you drew comes first. An animal photo is trained on only when the animal's box is solid:
   drawn by you, or scored at least SOLID_BOX. The others are left out (a guessed box would
   teach a patch of background as that animal), and the confirmed ones are listed as
   needing a box (GET /boxes, the card's "Needs a box"). Before that, the model being served
   looks at them again: where it finds an animal and gives it the name you gave, its box is
   used (own_boxes), so better models clear old photos without you. A box in a false spot (where the
   detector keeps seeing an animal on photos you said were empty) counts only if you drew it.
   Photos marked empty become background images (no boxes). Those you answered where the
   detector had seen an animal come first and are repeated.
   Each animal photo's main box is named after what it was (your answer, or the AI's when it
   was sure and nobody has answered): the animals with at least MIN_PER_NAME answered photos
   are classes of their own, everything else is "animal". So one model finds and names.
   People and vehicles are boxed on every photo by the COCO teacher (and by your own box on
   a photo you answered Person or Car). With at least MIN_PER_NAME photos of one, it is a
   class too, so the model finds it and doesn't take it for an animal or for nothing.
2. Split by time: the confirmed photos from the most recent ~20% of dates are the
   evaluation set and are never trained on. So are confirmed animal photos that no teacher
   could box (they can't be trained on, but they're the misses that matter most).
3. Train one YOLO that finds and names, from yolo11s (COCO) the first time, then from the
   trained model being served (so after an undo, from the model it went back to), in smaller
   steps so it adds to what it knows, and with its names kept in their places. Every
   photo is trained on whole and as the tiles the service cuts it into, so animals are the
   size the detector really sees them.
4. Score the model being served and the new one on the evaluation set, the way the service
   runs them (OpenVINO, tiles) at the integration's threshold. The new model is promoted
   if it names more of the held-back animals right without missing more of them (or raising
   many more false alarms), or misses fewer and makes at least 10% fewer mistakes in all
   (misses plus false alarms) while naming no fewer right. For each name it also finds the confidence from which that name was right
   at least SURE_PRECISION of the time (id.json beside the export): from there the
   integration can trust it without asking the AI.
5. A promoted model is exported to OpenVINO in WORK/models/trained-<n>/ and named in
   WORK/models/current.txt; the service switches to it within a minute.

Every round is recorded in WORK/train/history.json; WORK/train/status.json shows progress.
SIGTERM (Stop training) ends a round early: it is recorded as stopped and never promoted.

    python train.py [--if-needed] [--epochs 40] [--imgsz 960] [--baseline service|stored]
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import random
import re
import shutil
import signal
import sys
import time
import traceback

NOT_ANIMAL = {"nothing", "none", "no answer", "", "person", "bug", "spider", "leaf", "shadow", "vehicle", "car"}
CONFIRMED = {"right", "corrected"}
GENERIC = "animal"  # the class for animals without enough answered photos to have their own
MIN_PER_NAME = int(os.environ.get("NW_TRAIN_MIN_PER_NAME", "12"))
SURE_PRECISION = float(os.environ.get("NW_TRAIN_SURE_PRECISION", "0.95"))
# A name is trusted only after this many right answers above the line (5 in a row proves little).
SURE_MIN_COUNT = int(os.environ.get("NW_TRAIN_SURE_MIN", "15"))
OTHERS = ("person", "vehicle")  # classes that aren't animals
COCO_OTHERS = {0: "person", 2: "vehicle", 3: "vehicle", 5: "vehicle", 7: "vehicle"}  # car motorcycle bus truck
REASON_KIND = {"person": "person", "car": "vehicle"}  # what an answer says is there
OTHER_CONF = float(os.environ.get("NW_TRAIN_OTHER_CONF", "0.5"))  # teacher's, for people and vehicles
BALANCE = os.environ.get("NW_TRAIN_BALANCE", "1") not in ("0", "false", "off")
MAX_REPEAT = 3.0  # a very rare name is shown at most this many times as often
CLEAR_FLOOR = 0.5  # a person or vehicle scored below this never clears a photo of animals
SOLID_BOX = 0.35  # a detector's box scored at least this is taken as where the animal is
FOOLED_FROM = 0.2  # an "animal" scored this high on a photo you said had none fooled the detector
FOOLED_REPEAT = 2  # such a photo is shown to the training this many times
SPOT_VISITS = 3  # a false spot: an "animal" at the same place on a camera in this many visits you said were empty
SPOT_OVERLAP = 0.4  # how much two boxes must overlap to be the same place
LR_NEW, LR_KEEP = 0.001, 0.0002  # the training step: a new set of classes; the same ones again
MAX_TILES = int(os.environ.get("NW_TILES", "8"))
COCO_ANIMALS = list(range(14, 24))  # bird cat dog horse sheep cow elephant bear zebra giraffe
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def env(name: str, default: str) -> str:
    return os.environ.get(name, default)


class Stopped(BaseException):
    """Stop training was pressed (SIGTERM). A BaseException, so nothing on the way catches it
    (the GPU-failed retry on the CPU included)."""


_stop = {"asked": False, "hold": False}  # hold: past the point of no return (promoting)


def _on_term(_signum, _frame) -> None:
    _stop["asked"] = True
    if not _stop["hold"]:
        raise Stopped


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dataset", type=Path, default=Path(env("NW_DATASET", "/dataset")))
    p.add_argument("--work", type=Path, default=Path(env("NW_WORK", "/work")))
    p.add_argument("--megadetector", type=Path, default=Path(env("NW_MODEL", "/models/megadetector")))
    p.add_argument("--epochs", type=int, default=int(env("NW_TRAIN_EPOCHS", "20")))
    p.add_argument("--patience", type=int, default=int(env("NW_TRAIN_PATIENCE", "8")))
    p.add_argument("--lr", type=float, default=float(env("NW_TRAIN_LR", "0")),
                   help="the training step (0: chosen by whether the classes changed)")
    p.add_argument("--imgsz", type=int, default=int(env("NW_TRAIN_IMGSZ", "960")))
    p.add_argument("--batch", type=int, default=int(env("NW_TRAIN_BATCH", "8")))
    p.add_argument("--teacher-imgsz", type=int, default=1280)
    p.add_argument("--threshold", type=float, default=float(env("NW_TRAIN_THRESHOLD", "0.2")),
                   help="the integration's detector threshold, used to count misses and false alarms")
    p.add_argument("--min-new", type=int, default=int(env("NW_TRAIN_MIN_NEW", "100")))
    p.add_argument("--min-first", type=int, default=int(env("NW_TRAIN_MIN_FIRST", "40")))
    p.add_argument("--if-needed", action="store_true",
                   help="only train with enough new answered photos since the last round")
    p.add_argument("--baseline", choices=["service", "stored"], default="service",
                   help="score the current model by running it (service) or from the scores stored with each photo")
    p.add_argument("--device", default=env("NW_TRAIN_DEVICE", ""), help="torch device (default: xpu if available, else cpu)")
    p.add_argument("--no-promote", action="store_true", help="evaluate but never switch the service's model")
    return p.parse_args(argv)


# ---- dataset ----------------------------------------------------------------------------
@dataclass
class Sample:
    id: str
    jpg: Path
    meta: dict
    time: str
    date: str
    animal: bool
    trust: str  # confirmed | ai | skip
    boxes: list = field(default_factory=list)  # [x1, y1, x2, y2, conf] in jpg pixels
    name: str = ""  # what the animal is (your answer, else the AI's), title case
    main: int = -1  # which box is that animal (the others are just "animal")
    solid: bool = False  # its animal box is good enough to teach from (place_animal)
    why: str = ""  # "spot" when its box is in a false spot (it is not solid then)
    others: list = field(default_factory=list)  # people and vehicles: [x1, y1, x2, y2, kind]

    @property
    def unknown(self) -> bool:
        """"Unknown Cat": maybe several different animals. Kept together, never trained on."""
        return self.animal and self.name.lower().startswith("unknown ")

    @property
    def answered_kind(self) -> str | None:
        """"person" or "vehicle" when you answered that is what the photo shows."""
        if self.animal or self.trust != "confirmed":
            return None
        return REASON_KIND.get(str(self.meta.get("empty_reason") or "").lower())

    def has(self, kind: str) -> bool:
        return any(b[4] == kind for b in self.others)

    @property
    def empty_ok(self) -> bool:
        """Safe to use as a background (no animal) image."""
        if self.animal:
            return False
        return self.trust == "confirmed" or (
            self.trust == "ai" and str(self.meta.get("ai_confidence") or "").lower() == "high"
            and self.meta.get("named_by") != "local"
        )


def load_samples(dataset: Path) -> list[Sample]:
    out = []
    for js in sorted(dataset.rglob("*.json")):
        jpg = js.with_suffix(".jpg")
        if not jpg.exists():
            continue
        meta = read_record(js)
        if meta is None:
            continue
        by = (meta.get("labelled_by") or "").lower()
        trust = "confirmed" if by in CONFIRMED else "skip" if by == "unsure" else "ai"
        name = meta.get("label") if meta.get("label") is not None else meta.get("ai_animal")
        if str(name or "").strip().lower() == "no answer":
            trust = "skip"  # no AI looked and nobody said: unknown either way
        animal = str(name or "").strip().lower() not in NOT_ANIMAL
        stamp = str(meta.get("time") or "")
        date = js.parent.name if DATE.match(js.parent.name) else stamp[:10]
        named = str(name or "").strip()
        out.append(Sample(str(meta.get("id") or js.stem), jpg, meta, stamp, date, animal, trust,
                          name=named[:1].upper() + named[1:] if animal else ""))
    return [s for s in out if s.trust != "skip"]


def read_record(path: Path) -> dict | None:
    """A photo's record. One with leftovers after it (an interrupted rewrite) is read up to
    the end of its first object rather than thrown away."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        meta = json.loads(text)
    except ValueError:
        try:
            meta, _end = json.JSONDecoder().raw_decode(text.lstrip())
        except ValueError:
            return None
    return meta if isinstance(meta, dict) else None


def stored_boxes(s: Sample, w: int, h: int) -> list[list[float]]:
    """The animal boxes the detector stored, scaled from the original frame to the jpg."""
    d = s.meta.get("detector") or {}
    size = d.get("size") or [w, h]
    sx, sy = w / max(1, size[0]), h / max(1, size[1])
    return [
        [b["box"][0] * sx, b["box"][1] * sy, b["box"][2] * sx, b["box"][3] * sy, float(b["confidence"])]
        for b in d.get("boxes") or []
        if b.get("label") == "animal" and float(b.get("confidence", 0)) >= 0.1 and len(b.get("box") or []) == 4
    ]


def merge(boxes: list[list[float]], iou: float = 0.5) -> list[list[float]]:
    boxes = sorted(boxes, key=lambda b: -b[4])
    keep: list[list[float]] = []
    for b in boxes:
        if all(_iou(b, k) < iou for k in keep):
            keep.append(b)
    return keep


def _iou(a, b) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def false_spots(samples: list[Sample]) -> dict[str, list[list[float]]]:
    """Places (0-1 of the frame, per camera) where the detector keeps seeing an animal on
    photos you answered as having none: a rock, a shadow, a toy. A box there on an animal
    photo is more likely that than the animal."""
    found: dict[str, list[tuple[list[float], tuple]]] = {}
    for s in samples:
        if s.animal or s.trust != "confirmed":
            continue
        size = (s.meta.get("detector") or {}).get("size") or []
        if not (len(size) == 2 and all(size)):
            continue
        for x1, y1, x2, y2, _c in [b for b in stored_boxes(s, 1, 1) if b[4] >= FOOLED_FROM]:  # 0-1 of the frame
            found.setdefault(str(s.meta.get("camera") or ""), []).append(([x1, y1, x2, y2], burst(s)))
    spots: dict[str, list[list[float]]] = {}
    for camera, boxes in found.items():
        groups: list[tuple[list[float], set]] = []
        for box, visit in boxes:
            for place, visits in groups:
                if _iou(box, place) >= SPOT_OVERLAP:
                    visits.add(visit)
                    break
            else:
                groups.append((box, {visit}))
        if places := [place for place, visits in groups if len(visits) >= SPOT_VISITS]:
            spots[camera] = places
    return spots


def place_animal(
    s: Sample, found: list, w: int, h: int, spots: dict | None = None, own: dict | None = None
) -> None:
    """Fill s.boxes, s.main and s.solid from your box, the teacher's (found) and the
    detector's stored ones. Solid: you drew it, or a detector scored it at least SOLID_BOX,
    and it isn't in a false spot (a place the detector keeps seeing an animal that you say
    isn't there: only a box you drew counts there). Anything less is a guess at where the
    animal is, which would teach a patch of background as that animal. own: the box a trained
    model put around it later (own_boxes); used when nothing else is solid and the name it
    gave is still your answer."""
    mine = user_box(s, w, h)
    s.boxes = merge(mine + [list(b) for b in found] + stored_boxes(s, w, h))
    s.main = main_box(s, w, h)
    s.solid = s.main >= 0 and (bool(mine) or s.boxes[s.main][4] >= SOLID_BOX)
    s.why = ""
    if s.solid and not mine:
        x1, y1, x2, y2 = s.boxes[s.main][:4]
        box = [x1 / w, y1 / h, x2 / w, y2 / h]
        if any(_iou(box, spot) >= 0.3 for spot in (spots or {}).get(str(s.meta.get("camera") or ""), [])):
            s.solid, s.why = False, "spot"
    if not s.solid and own and s.trust == "confirmed" and own.get("name") == s.name:
        box = [float(v) for v in own["box"]]
        s.boxes = [box, *(b for b in s.boxes if _iou(b, box) < 0.5)]
        s.main, s.solid, s.why = 0, True, ""


def needs_box(s: Sample) -> bool:
    """You said which animal this is and it has no solid box: training leaves it out until
    somebody draws one (or says it can't be boxed)."""
    return s.animal and s.trust == "confirmed" and not s.unknown and not s.solid and not s.meta.get("box_skip")


def waiting_for_box(dataset: Path, work: Path, sizes: dict) -> list[Sample]:
    """The photos needs_box is true of, newest first, without any training libraries (the
    service lists them). sizes: photo sizes already read, kept by the caller."""
    from PIL import Image  # noqa: PLC0415

    cache = read_json(work / "train" / "labels-cache.json", {})
    out = []
    everything = load_samples(dataset)
    spots = false_spots(everything)
    for s in everything:
        if not (s.animal and s.trust == "confirmed"):
            continue
        if s.id not in sizes:
            try:
                with Image.open(s.jpg) as im:
                    sizes[s.id] = im.size
            except OSError:
                continue
        seen = cache.get(s.id) or {}
        place_animal(s, seen.get("boxes", []), *sizes[s.id], spots, seen.get("own"))
        if needs_box(s):
            out.append(s)
    return sorted(out, key=lambda s: s.time, reverse=True)


def fooled_boxes(s: Sample, w: int, h: int) -> list[list[float]]:
    """Where the detector saw an animal on a photo you answered as having none."""
    if s.animal or s.trust != "confirmed":
        return []
    return [b for b in stored_boxes(s, w, h) if b[4] >= FOOLED_FROM]


def teacher_boxes(samples: list[Sample], work: Path, imgsz: int, device: str, status) -> None:
    """Fill s.boxes for animal photos: COCO YOLO11m (cached per id) + the stored boxes."""
    from PIL import Image  # noqa: PLC0415

    cache_path = work / "train" / "labels-cache.json"
    cache = read_json(cache_path, {})
    key = f"yolo11m@{imgsz}"
    todo = [s for s in samples if s.animal and (cache.get(s.id) or {}).get("teacher") != key]
    if todo:
        from ultralytics import YOLO  # noqa: PLC0415

        teacher = YOLO(weights(work, "yolo11m.pt"))
        for i, s in enumerate(todo):
            if i % 20 == 0:
                status(stage="labelling", done=i, total=len(todo))
            r = teacher.predict(str(s.jpg), imgsz=imgsz, conf=0.1, classes=COCO_ANIMALS, device=device, verbose=False)[0]
            cache[s.id] = {
                "teacher": key,
                "boxes": [[round(v, 1) for v in b] + [round(float(c), 3)]
                          for b, c in zip(r.boxes.xyxy.tolist(), r.boxes.conf.tolist())],
                **({"own": own} if (own := (cache.get(s.id) or {}).get("own")) else {}),
            }
        write_json(cache_path, cache)
    spots = false_spots(samples)
    for s in samples:
        if s.animal:
            with Image.open(s.jpg) as im:
                size = im.size
            seen = cache.get(s.id) or {}
            place_animal(s, seen.get("boxes", []), *size, spots, seen.get("own"))


def own_boxes(samples: list[Sample], model_dir: Path, work: Path, status) -> int:
    """The served model's look at the answered photos no solid box was found on: most were
    checked by an earlier, weaker model. Its box is used only where it scores at least
    SOLID_BOX, is outside the false spots, and carries the name you gave: a wrong place would
    hardly look like that animal to it. Kept in the labels cache. How many it boxed."""
    from PIL import Image  # noqa: PLC0415

    todo = [s for s in samples if needs_box(s)]
    if not todo:
        return 0
    status(stage="boxing the photos that need one")
    cache_path = work / "train" / "labels-cache.json"
    cache = read_json(cache_path, {})
    spots = false_spots(samples)
    boxed = 0
    for s, found in zip(todo, run_model(model_dir, todo, work)):
        with Image.open(s.jpg) as im:
            w, h = im.size
        places = spots.get(str(s.meta.get("camera") or ""), [])
        good = [
            d for d in found
            if d["label"] == "animal" and d.get("name") == s.name and d["confidence"] >= SOLID_BOX
            and not any(_iou([d["box"][0] / w, d["box"][1] / h, d["box"][2] / w, d["box"][3] / h], p) >= 0.3 for p in places)
        ]
        if not good:
            continue
        top = max(good, key=lambda d: d["confidence"])
        own = {"name": s.name, "model": model_dir.name,
               "box": [*(round(float(v), 1) for v in top["box"]), round(float(top["confidence"]), 3)]}
        seen = cache.setdefault(s.id, {})
        seen["own"] = own
        place_animal(s, seen.get("boxes", []), w, h, spots, own)
        boxed += 1
    write_json(cache_path, cache)
    return boxed


def other_boxes(samples: list[Sample], work: Path, imgsz: int, device: str, status) -> None:
    """Fill s.others on every photo: the COCO teacher's people and vehicles (cached per id).
    On a photo you answered Person or Car, a box you drew comes first. On an animal photo,
    anything lying over the animal itself is dropped: you said an animal is there."""
    from PIL import Image  # noqa: PLC0415

    cache_path = work / "train" / "labels-cache.json"
    cache = read_json(cache_path, {})
    key = f"yolo11m@{imgsz}>{OTHER_CONF}"
    todo = [s for s in samples if (cache.get(s.id) or {}).get("others_by") != key]
    if todo:
        from ultralytics import YOLO  # noqa: PLC0415

        teacher = YOLO(weights(work, "yolo11m.pt"))
        for i, s in enumerate(todo):
            if i % 20 == 0:
                status(stage="labelling people and vehicles", done=i, total=len(todo))
                if i:
                    write_json(cache_path, cache)  # a stopped round keeps what it looked at
            try:
                r = teacher.predict(str(s.jpg), imgsz=imgsz, conf=OTHER_CONF, classes=list(COCO_OTHERS),
                                    device=device, verbose=False)[0]
            except OSError as err:  # one unreadable photo doesn't end the round
                print(f"No people or vehicle boxes for {s.id}: {err}", flush=True)
                continue
            entry = cache.setdefault(s.id, {})
            entry["others_by"] = key
            entry["others"] = [[round(v, 1) for v in b] + [COCO_OTHERS[int(c)]]
                               for b, c in zip(r.boxes.xyxy.tolist(), r.boxes.cls.tolist())]
        write_json(cache_path, cache)
    for s in samples:
        found = [list(b) for b in (cache.get(s.id) or {}).get("others", [])]
        kind = s.answered_kind
        if kind and s.meta.get("user_box"):
            with Image.open(s.jpg) as im:
                mine = user_box(s, *im.size)
            if mine:
                drawn = mine[0][:4]
                found = [[*drawn, kind]] + [b for b in found if _iou(b, drawn) < 0.5]
        if s.animal and 0 <= s.main < len(s.boxes):
            found = [b for b in found if _iou(b, s.boxes[s.main]) < 0.5]
        s.others = found


def pick_others(samples: list[Sample]) -> list[str]:
    """People and vehicles with enough photos to be classes of their own."""
    return [k for k in OTHERS if sum(s.has(k) for s in samples) >= MIN_PER_NAME]


def unfound(s: Sample, names: list[str]) -> bool:
    """You said a person (or car) is there and nothing boxed it: training on it would teach
    that nothing is."""
    return s.answered_kind in names and not s.has(s.answered_kind)


def others_score(found: list[list[dict]], evals: list[Sample], kinds: list[str], threshold: float) -> dict:
    """People and vehicles on the held-back photos: of those showing one (your answer, or
    the teacher's box), how many the model found; and on how many others it reported one."""
    out = {}
    for kind in kinds:
        photos = hits = extra = 0
        for f, s in zip(found, evals):
            there = s.has(kind) or s.answered_kind == kind
            said = any(d["label"] == kind and d["confidence"] >= threshold for d in f)
            photos += there
            hits += there and said
            extra += said and not there
        out[kind] = {"photos": photos, "found": hits, "extra": extra}
    return out


def clear_lines(found: list[list[dict]], evals: list[Sample], kinds: list[str], threshold: float) -> dict:
    """Per person / vehicle: the lowest score from which every held-back photo where the model
    reported it, and no animal, really had no animal. From there up a check needs no AI. One
    wrongly cleared animal ends the line above it, and it takes SURE_MIN_COUNT photos."""
    lines = {}
    for kind in kinds:
        rows = []
        for f, s in zip(found, evals):
            if any(d["label"] == "animal" and d["confidence"] >= threshold for d in f):
                continue  # an animal was found too: the AI looks anyway
            score = max((d["confidence"] for d in f if d["label"] == kind), default=0.0)
            if score >= CLEAR_FLOOR:
                rows.append((score, s.animal))
        highest_wrong = max((score for score, animal in rows if animal), default=0.0)
        above = [score for score, _animal in rows if score > highest_wrong]
        if len(above) >= SURE_MIN_COUNT:
            lines[kind] = round(min(above) + 0.0005, 3)  # never rounded down onto a wrong one
    return lines


def animals_only(found: list[list[dict]]) -> list[list[dict]]:
    return [[d for d in f if d["label"] == "animal"] for f in found]


def main_box(s: Sample, w: int, h: int) -> int:
    """The box of the animal the photo is labelled as: the one overlapping where the AI said
    it was most, else the most confident."""
    if not s.boxes:
        return -1
    if user_box(s, w, h):  # a person marked it: that box (first, with the top score)
        return 0
    said = ai_box(s, w, h)
    if said:
        overlaps = [_iou(b, said[0]) for b in s.boxes]
        if max(overlaps) > 0:
            return overlaps.index(max(overlaps))
    return max(range(len(s.boxes)), key=lambda i: s.boxes[i][4])


def pick_names(samples: list[Sample]) -> list[str]:
    """The classes: animals with at least MIN_PER_NAME answered, boxed photos (most first),
    then "animal" for everything else."""
    counts: dict[str, int] = {}
    for s in samples:
        if s.animal and s.trust == "confirmed" and s.solid and s.name.lower() != GENERIC and not s.unknown:
            counts[s.name] = counts.get(s.name, 0) + 1
    return [n for n, c in sorted(counts.items(), key=lambda kv: -kv[1]) if c >= MIN_PER_NAME] + [GENERIC]


def keep_places(names: list[str], before: list[str]) -> list[str]:
    """The classes in the order the model already has them, new ones after. Ordered by photo
    count, two names trading places would make the model unlearn both."""
    return [n for n in before if n in names] + [n for n in names if n not in before]


def class_of(s: Sample, names: list[str]) -> int | None:
    """The class of the photo's main box; None when it shouldn't be trained on (the AI named
    one of the classes without being sure, and nobody has answered)."""
    if s.name in names:
        # A name the local model gave itself (named_by: local) teaches it nothing new, and a
        # wrong one would teach it its own mistake.
        sure = s.trust == "confirmed" or (
            str(s.meta.get("ai_confidence") or "").lower() == "high" and s.meta.get("named_by") != "local"
        )
        return names.index(s.name) if sure else None
    return names.index(GENERIC)


def user_box(s: Sample, w: int, h: int) -> list[list[float]]:
    """Where a person marked the animal (0-1 of the frame): used before any other box. Its
    score of 1 puts it first, and a teacher's box over the same animal gives way to it."""
    b = s.meta.get("user_box")
    if not (isinstance(b, list) and len(b) == 4):
        return []
    x1, y1, x2, y2 = (float(v) for v in b)
    if not (0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1):
        return []
    return [[x1 * w, y1 * h, x2 * w, y2 * h, 1.0]]


def ai_box(s: Sample, w: int, h: int) -> list[list[float]]:
    """Where the AI said the animal was (0-1 of the frame): it picks which of the boxes is
    the animal. Too rough to teach from by itself."""
    b = s.meta.get("ai_box")
    if not (isinstance(b, list) and len(b) == 4):
        return []
    x1, y1, x2, y2 = (float(v) for v in b)
    if not (0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1):
        return []
    return [[x1 * w, y1 * h, x2 * w, y2 * h, 0.5]]


def split(samples: list[Sample]) -> tuple[list[Sample], list[Sample]]:
    """(train, eval). Eval: confirmed photos from the newest ~20% of dates, plus high-confidence
    'nothing' photos from those dates as the empty side (confirmed empty photos are rare, and
    false alarms can't be counted without them), plus confirmed animal photos no teacher
    could box."""
    dates = sorted({s.date for s in samples})
    k = max(1, round(len(dates) * 0.2)) if len(dates) >= 2 else 0
    recent = set(dates[-k:]) if k else set()
    if not recent:  # a single day: the newest 20% of photos instead
        ordered = sorted(samples, key=lambda s: s.time)
        newest = {s.id for s in ordered[int(len(ordered) * 0.8):]}
    evals, train = [], []
    for s in samples:
        is_recent = s.date in recent if recent else s.id in newest
        if is_recent and (s.trust == "confirmed" or s.empty_ok):
            evals.append(s)
        elif s.animal and s.trust == "confirmed" and not s.boxes:
            evals.append(s)
        elif (s.animal and s.boxes) or s.empty_ok:
            train.append(s)
    return train, evals


def tiles_of(w: int, h: int, size: int) -> list[tuple[int, int, int, int]]:
    """The tiles the service cuts a frame into (detector.Detector.tiles)."""
    import math  # noqa: PLC0415

    target = float(size)
    while True:
        cols, rows = math.ceil(w / target), math.ceil(h / target)
        if cols * rows <= MAX_TILES:
            break
        target *= 1.15
    if cols * rows <= 1:
        return []
    tw, th = w / cols, h / rows
    pad_x, pad_y = tw * 0.1, th * 0.1
    return [
        (max(0, int(c * tw - pad_x)), max(0, int(r * th - pad_y)),
         min(w, int((c + 1) * tw + pad_x)), min(h, int((r + 1) * th + pad_y)))
        for r in range(rows) for c in range(cols)
    ]


def label_lines(s: Sample, names: list[str], region: tuple[int, int, int, int]) -> list[str]:
    """YOLO label lines for the boxes inside region (x0, y0, x1, y1 of the photo): a box
    counts when at least half of it is inside, and is clipped to the region."""
    x0, y0, x1, y1 = region
    main, generic = class_of(s, names), names.index(GENERIC)
    lines = []
    for i, (bx1, by1, bx2, by2, _c) in enumerate(s.boxes):
        cx1, cy1 = max(float(x0), bx1), max(float(y0), by1)
        cx2, cy2 = min(float(x1), bx2), min(float(y1), by2)
        if cx2 - cx1 < 2 or cy2 - cy1 < 2:
            continue
        if (cx2 - cx1) * (cy2 - cy1) < 0.5 * max(1.0, (bx2 - bx1) * (by2 - by1)):
            continue
        lines.append(_line(main if i == s.main else generic, (cx1, cy1, cx2, cy2), region))
    for bx1, by1, bx2, by2, kind in s.others:
        cx1, cy1 = max(float(x0), bx1), max(float(y0), by1)
        cx2, cy2 = min(float(x1), bx2), min(float(y1), by2)
        if kind not in names or cx2 - cx1 < 2 or cy2 - cy1 < 2:
            continue
        if (cx2 - cx1) * (cy2 - cy1) < 0.5 * max(1.0, (bx2 - bx1) * (by2 - by1)):
            continue
        lines.append(_line(names.index(kind), (cx1, cy1, cx2, cy2), region))
    return lines


def _line(k: int, box: tuple, region: tuple) -> str:
    (cx1, cy1, cx2, cy2), (x0, y0, x1, y1) = box, region
    rw, rh = x1 - x0, y1 - y0
    return f"{k} {((cx1 + cx2) / 2 - x0) / rw:.6f} {((cy1 + cy2) / 2 - y0) / rh:.6f} {(cx2 - cx1) / rw:.6f} {(cy2 - cy1) / rh:.6f}"


def burst(s: Sample) -> tuple:
    """Photos of one visit (same camera, same hour) look nearly alike: they stay together."""
    return (s.date, str(s.meta.get("camera") or ""), s.time[11:13])


def balance(train: list[Sample], names: list[str]) -> tuple[dict[str, int], dict[str, float]]:
    """So a vague shape isn't taken for whoever has the most photos: each name with fewer
    photos than the commonest is shown more often (the square root of the gap, at most
    MAX_REPEAT times). Returns extra copies per photo id, and each name's factor."""
    per: dict[int, list[str]] = {}
    for s in sorted(train, key=lambda s: s.id):
        k = class_of(s, names) if s.animal else None
        if k is not None and names[k] != GENERIC:
            per.setdefault(k, []).append(s.id)
    if not per or not BALANCE:
        return {}, {}
    top = max(len(ids) for ids in per.values())
    extra, factors = {}, {}
    for k, ids in per.items():
        factor = min(MAX_REPEAT, (top / len(ids)) ** 0.5)
        more = round((factor - 1) * len(ids))
        factors[names[k]] = round(1 + more / len(ids), 2)
        for i, sid in enumerate(ids):
            if n := more // len(ids) + (i < more % len(ids)):
                extra[sid] = n
    return extra, factors


def build_yolo_dataset(train: list[Sample], root: Path, names: list[str], imgsz: int = 960, seed: int = 0) -> tuple[Path, int]:
    """images/{train,val} + labels/{train,val} + data.yaml. val (about 20% of the animal and
    of the empty photos, whole visits at a time so near-identical frames don't sit on both
    sides) only picks the best epoch and stops early; it is not the evaluation set.

    Each animal photo goes in whole and as every service tile holding one of its boxes, so
    the model trains on animals at the size it will see them. There are usually far more
    empty photos than animal ones: as many as the animal photos are kept (at least 200),
    half of them as a tile. Those that fooled the detector (fooled_boxes) are kept first, go
    in as the tiles where it saw something, are repeated, and are the last to be used for val.
    In training (never in val) rarer names are repeated (balance)."""
    from PIL import Image  # noqa: PLC0415

    shutil.rmtree(root, ignore_errors=True)
    rng = random.Random(seed)
    parts: dict[str, list[Sample]] = {"val": [], "train": []}
    n_animals = sum(s.animal for s in train)
    for animal in (True, False):
        group = sorted((s for s in train if s.animal == animal), key=lambda s: s.id)
        rng.shuffle(group)
        if not animal:  # kept first: those that fooled it, then a person, a car, leaves...
            group.sort(key=lambda s: (
                not fooled_boxes(s, 1, 1),
                not (s.meta.get("empty_reason") or ("person" in names and s.has("person"))),
            ))
            group = group[: max(200, n_animals)]
            rng.shuffle(group)  # not in order of importance: the first visits go to val
        n_val = max(1, round(len(group) * 0.2)) if len(group) > 1 else 0
        visits: dict[tuple, list[Sample]] = {}
        for s in group:
            visits.setdefault(burst(s), []).append(s)
        # whole visits into val until it has its share (one that fooled the detector only if
        # there are no others: it is what training should learn from)
        for visit in sorted(visits.values(), key=lambda v: any(fooled_boxes(x, 1, 1) for x in v)):
            part = "val" if len([x for x in parts["val"] if x.animal == animal]) < n_val and len(visits) > 1 else "train"
            parts[part] += visit
        if n_val and not any(x.animal == animal for x in parts["train"]):  # one visit only: split it
            mine = [x for x in parts["val"] if x.animal == animal]
            parts["val"] = [x for x in parts["val"] if x.animal != animal] + mine[:n_val]
            parts["train"] += mine[n_val:]
    extra, _factors = balance(parts["train"], names)
    extra.update({s.id: FOOLED_REPEAT - 1 for s in parts["train"] if fooled_boxes(s, 1, 1)})
    for part, group in parts.items():
        (root / "images" / part).mkdir(parents=True)
        (root / "labels" / part).mkdir(parents=True)
        for n, s in enumerate(group):
            with Image.open(s.jpg) as im:
                w, h = im.size
                regions = tiles_of(w, h, imgsz)
                if s.animal:
                    wanted = [(t, label_lines(s, names, t)) for t in regions]
                    wanted = [(t, lines) for t, lines in wanted if lines]
                else:  # up to two tiles holding a person or vehicle, else every other photo gives one
                    wanted = [(t, label_lines(s, names, t)) for t in regions]
                    wanted = [(t, lines) for t, lines in wanted if lines][:2]
                    spots = [((b[0] + b[2]) / 2, (b[1] + b[3]) / 2) for b in fooled_boxes(s, w, h)]
                    fooling = [t for t in regions if any(t[0] <= x < t[2] and t[1] <= y < t[3] for x, y in spots)][:2]
                    if fooling:
                        wanted = [(t, label_lines(s, names, t)) for t in fooling] + [x for x in wanted if x[0] not in fooling]
                    elif not wanted and regions and (n % 2 or s.meta.get("empty_reason")):
                        t = rng.choice(regions)
                        wanted = [(t, label_lines(s, names, t))]
                stems = [s.id] + [f"{s.id}_r{c}" for c in range(1, 1 + (extra.get(s.id, 0) if part == "train" else 0))]
                for k, (t, lines) in enumerate(wanted):
                    tile = im.convert("RGB").crop(t)
                    for stem in stems:
                        tile.save(root / "images" / part / f"{stem}_t{k}.jpg", "JPEG", quality=90)
                        (root / "labels" / part / f"{stem}_t{k}.txt").write_text("\n".join(lines), encoding="utf-8")
            lines = label_lines(s, names, (0, 0, w, h))
            for stem in stems:
                dest = root / "images" / part / f"{stem}.jpg"
                if os.name == "posix":
                    dest.symlink_to(s.jpg.resolve())
                else:
                    shutil.copyfile(s.jpg, dest)
                (root / "labels" / part / f"{stem}.txt").write_text("\n".join(lines), encoding="utf-8")
    yaml_path = root / "data.yaml"
    listed = "".join(f"  {i}: {json.dumps(n)}\n" for i, n in enumerate(names))
    yaml_path.write_text(
        f"path: {root.resolve().as_posix()}\ntrain: images/train\nval: images/val\nnames:\n{listed}",
        encoding="utf-8",
    )
    return yaml_path, sum(s.animal for s in parts["val"])


# ---- evaluation -------------------------------------------------------------------------
def run_model(model_dir: Path, evals: list[Sample], work: Path) -> list[list[dict]]:
    """Every detection per photo, run exactly as the service runs the model."""
    from PIL import Image  # noqa: PLC0415

    import detector as det  # noqa: PLC0415

    model = det.env_detector(model_dir, det.make_core(work))
    model.min_conf = min(model.min_conf, 0.05)
    out = []
    for s in evals:
        with Image.open(s.jpg) as im:
            out.append(model.detect(im.convert("RGB")))
    return out


def best_scores(found: list[list[dict]]) -> list[float]:
    return [max((d["confidence"] for d in f), default=0.0) for f in found]


def naming(found: list[list[dict]], evals: list[Sample], names: list[str], threshold: float) -> dict:
    """How well the model names the held-back photos. A photo's answer is its most confident
    box's name (at or above the detector threshold). Per name: right/total, and `sure`, the
    lowest name score from which that name was right at least SURE_PRECISION of the time.
    Every other held-back photo it gave that name to counts against it: another of your
    animals, an animal with no name of its own (a lookalike), or an empty photo."""
    guesses: dict[str, list[tuple[float, bool]]] = {}
    right = total = 0
    per: dict[str, dict] = {n: {"photos": 0, "right": 0} for n in names if n not in (GENERIC, *OTHERS)}
    for f, s in zip(found, evals):
        top = max(f, key=lambda d: d["confidence"], default=None)
        said = top.get("name") if top and top["confidence"] >= threshold else None
        truth = s.name if s.animal and s.trust == "confirmed" and s.name in per else None
        if truth:
            total += 1
            per[truth]["photos"] += 1
            if said == truth:
                right += 1
                per[truth]["right"] += 1
        if said in per:
            guesses.setdefault(said, []).append((top.get("name_confidence", top["confidence"]), said == truth))
    sure: dict[str, float] = {}
    for name, rows in guesses.items():
        rows.sort(key=lambda r: -r[0])
        hits = 0
        for i, (conf, ok) in enumerate(rows, 1):
            hits += ok
            if hits / i >= SURE_PRECISION and hits >= SURE_MIN_COUNT:
                sure[name] = conf  # from here up, right often enough
    for name, line in sure.items():
        rows = guesses[name]
        per[name]["sure_from"] = round(line, 3)
        per[name]["sure_right"] = sum(ok for c, ok in rows if c >= line)
    return {"named": total, "named_right": right, "names": per, "sure": {k: round(v, 3) for k, v in sure.items()}}


def stored_scores(evals: list[Sample]) -> list[float]:
    return [float((s.meta.get("detector") or {}).get("animal") or 0.0) for s in evals]


def metrics(scores: list[float], evals: list[Sample], threshold: float) -> dict:
    animals = [sc for sc, s in zip(scores, evals) if s.animal]
    empty = [sc for sc, s in zip(scores, evals) if not s.animal]
    misses = sum(sc < threshold for sc in animals)
    false_alarms = sum(sc >= threshold for sc in empty)
    return {
        "animals": len(animals),
        "empty": len(empty),
        "misses": misses,
        "false_alarms": false_alarms,
        "recall": round(1 - misses / len(animals), 3) if animals else None,
        "agreement": round(1 - (misses + false_alarms) / len(evals), 3) if evals else None,
        "missed_ids": [s.id for sc, s in zip(scores, evals) if s.animal and sc < threshold][:50],
        "false_alarm_ids": [s.id for sc, s in zip(scores, evals) if not s.animal and sc >= threshold][:50],
    }


def better(before: dict, after: dict) -> bool:
    """Names more held-back animals right without missing more of them or raising more false
    alarms; or misses fewer and makes at least 10% fewer mistakes in all (misses plus false
    alarms), naming no fewer right. (Every false alarm is an AI call on an empty picture, so
    a few more names right never pays for more of them; only fewer misses can.)"""
    if not after["animals"]:
        return False
    mistakes = lambda m: m["misses"] + m["false_alarms"]  # noqa: E731
    named, named_before = after.get("named_right", 0), before.get("named_right", 0)
    alarms_ok = after["false_alarms"] <= before["false_alarms"]
    if named > named_before and after["misses"] <= before["misses"] and alarms_ok:
        return True
    return (
        named >= named_before
        and after["misses"] < before["misses"]
        and mistakes(after) <= 0.9 * mistakes(before)
    )


# ---- helpers ----------------------------------------------------------------------------
def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(path)


def weights(work: Path, name: str) -> str:
    """A COCO checkpoint, downloaded once into WORK/train/weights."""
    folder = work / "train" / "weights"
    folder.mkdir(parents=True, exist_ok=True)
    return str(folder / name)


def loader_workers() -> int:
    """2 data-loading processes, or none when Docker's default 64 MB /dev/shm would crash them."""
    try:
        if os.name == "posix" and shutil.disk_usage("/dev/shm").total < 512 * 1024 * 1024:
            return 0
    except OSError:
        return 0
    return 2


def pick_device(wanted: str) -> str:
    if wanted:
        return wanted
    import torch  # noqa: PLC0415

    if not (hasattr(torch, "xpu") and torch.xpu.is_available()):
        return "cpu"
    try:  # the GPU is visible, but check it can really compute before relying on it
        x = torch.ones(256, 256, device="xpu")
        float((x @ x).sum().cpu())
    except Exception as err:  # noqa: BLE001 - e.g. a driver too old for this torch
        print(f"Intel GPU found but unusable ({err}); training on the CPU", flush=True)
        return "cpu"
    return "xpu"


def export_openvino(best_pt: Path, imgsz: int, target: Path) -> Path:
    from ultralytics import YOLO  # noqa: PLC0415

    try:
        out = YOLO(str(best_pt)).export(format="openvino", imgsz=imgsz, half=True, dynamic=False, verbose=False)
    except Exception as err:  # noqa: BLE001 - FP16 compression unsupported: plain FP32
        print(f"FP16 export failed ({err}); exporting FP32", flush=True)
        out = YOLO(str(best_pt)).export(format="openvino", imgsz=imgsz, half=False, dynamic=False, verbose=False)
    shutil.rmtree(target, ignore_errors=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(out), str(target))
    shutil.copyfile(best_pt, target / "best.pt")  # the next round starts from it
    return target


# ---- the round --------------------------------------------------------------------------
def run(args: argparse.Namespace) -> int:
    work = args.work
    tdir = work / "train"
    tdir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("YOLO_CONFIG_DIR", str(tdir / "ultralytics"))
    sys.path.insert(0, str(Path(__file__).parent))
    if hasattr(os, "nice"):  # low priority, so detection stays responsive (already 10 under the app)
        try:
            os.nice(max(0, 10 - os.nice(0)))
        except OSError:
            pass
    status_path = tdir / "status.json"
    history_path = tdir / "history.json"
    started = time.time()
    state = {"state": "running", "pid": os.getpid(), "started": datetime.now().isoformat(timespec="seconds")}
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_term)

    def status(**kw) -> None:
        if "done" not in kw:  # progress counts belong to the stage that set them
            state.pop("done", None)
            state.pop("total", None)
        state.update(kw)
        write_json(status_path, state)

    try:
        status(stage="reading the dataset")
        history = read_json(history_path, [])
        samples = load_samples(args.dataset)
    except Stopped:
        status(state="stopped", stage="stopped", finished=datetime.now().isoformat(timespec="seconds"))
        return 0
    confirmed = [s for s in samples if s.trust == "confirmed"]
    confirmed_animals = sum(s.animal for s in confirmed)
    if args.if_needed:
        # A stopped or failed round doesn't count: new photos are counted from the last real one.
        last = next(
            (h for h in reversed(history) if "confirmed" in h and not h.get("error") and not h.get("stopped")), None
        )
        if last is None and confirmed_animals < args.min_first:
            status(state="skipped", stage=f"only {confirmed_animals} answered animal photos (need {args.min_first})")
            return 0
        if last is not None and len(confirmed) - last["confirmed"] < args.min_new:
            status(state="skipped", stage=f"only {len(confirmed) - last['confirmed']} new answered photos (need {args.min_new})")
            return 0

    n = len(history) + 1
    entry: dict = {"round": n, "time": state["started"], "confirmed": len(confirmed), "promoted": False}
    try:
        device = pick_device(args.device)
        entry["device"] = device
        from ultralytics import settings  # noqa: PLC0415

        settings.update({"sync": False, "weights_dir": str(tdir / "weights"), "runs_dir": str(tdir / "runs")})

        teacher_boxes(samples, work, args.teacher_imgsz, device, status)
        import detector as det  # noqa: PLC0415
        from ultralytics import YOLO  # noqa: PLC0415

        current_dir = det.production_dir(work, args.megadetector)
        # From the trained model being served (not simply the last promoted one: that may have
        # been undone), else from COCO.
        previous = current_dir / "best.pt" if (current_dir / "best.pt").exists() else None
        known = [str(n) for _i, n in sorted(YOLO(str(previous)).names.items())] if previous else []
        own_boxed = own_boxes(samples, current_dir, work, status) if previous else 0
        other_boxes(samples, work, args.teacher_imgsz, device, status)
        kinds = pick_others(samples)
        names = keep_places(pick_names(samples) + kinds, known)
        entry["names"] = names
        train, evals = split(samples)
        train = [
            s for s in train
            if not s.unknown and not unfound(s, names)
            and (not s.animal or (s.solid and class_of(s, names) is not None))
        ]
        boxed = [s for s in train if s.animal]
        unboxed = [s for s in evals if s.animal and s.trust == "confirmed" and not s.boxes]
        entry["samples"] = {
            "total": len(samples),
            "train_animals": len(boxed),
            "train_empty": len(train) - len(boxed),
            "train_boxes": sum(len(s.boxes) for s in boxed),
            "unboxed_confirmed_animals": len(unboxed),
            "boxed_by_the_model": own_boxed,
            "waiting_for_a_box": sum(needs_box(s) for s in samples),
            "in_false_spots": sum(s.why == "spot" for s in samples),
            "train_fooled": sum(bool(fooled_boxes(s, 1, 1)) for s in train),
            "eval_animals": sum(s.animal for s in evals),
            "eval_empty": sum(not s.animal for s in evals),
            "per_name": {
                n: sum(s.has(n) for s in train) if n in kinds else sum(1 for s in boxed if class_of(s, names) == i)
                for i, n in enumerate(names)
            },
        }
        entry["balance"] = balance(train, names)[1]
        print("Samples:", entry["samples"], "balance:", entry["balance"], flush=True)
        if len(boxed) < 10 or not any(s.animal for s in evals):
            raise RuntimeError("not enough labelled photos to train and evaluate")

        # Before: the model being served now.
        status(stage="scoring the current model")
        if args.baseline == "stored":
            before_scores, before_name, before_found = stored_scores(evals), "stored detector scores", None
        else:
            everything = run_model(current_dir, evals, work)
            before_found = animals_only(everything)
            before_scores, before_name = best_scores(before_found), current_dir.name
        entry["before"] = {"model": before_name, **metrics(before_scores, evals, args.threshold)}
        if before_found is not None:
            entry["before"].update(naming(before_found, evals, names, args.threshold))
            entry["before"]["others"] = others_score(everything, evals, kinds, args.threshold)
        print("Before:", entry["before"], flush=True)

        # Train.
        start = str(previous) if previous else weights(work, "yolo11s.pt")
        entry["start_from"] = Path(start).parent.name if previous else "yolo11s.pt"
        data_yaml, val_animals = build_yolo_dataset(train, tdir / "data", names, args.imgsz)
        # With only a few animals to validate on, the "best" epoch is noise (often an early,
        # barely trained one): then train every epoch and keep the last.
        small = val_animals < 30
        entry["checkpoint"] = "last" if small else "best"
        # The same classes as before: small steps, so it isn't knocked off what it knows. A new
        # class starts the naming part afresh, which needs the full step.
        entry["step"] = step = args.lr or (LR_KEEP if known == names else LR_NEW)
        t0 = time.time()

        def fit(on: str) -> YOLO:
            model = YOLO(start)
            model.add_callback(
                "on_fit_epoch_end",
                lambda trainer: status(stage="training", epoch=min(trainer.epoch + 1, trainer.epochs), epochs=trainer.epochs),
            )
            status(stage="training", epoch=0, epochs=args.epochs)
            model.train(
                data=str(data_yaml), epochs=args.epochs, patience=0 if small else args.patience, imgsz=args.imgsz,
                batch=args.batch, device=on, workers=loader_workers(), seed=0, deterministic=True,
                project=str(tdir / "runs"), name=f"round-{n}", exist_ok=True, plots=False, verbose=False,
                cache=False, amp=on not in ("cpu", "xpu"),
                # A small dataset with few boxes per batch: Ultralytics' automatic choice (AdamW plus a
                # 0.1 bias learning rate during warm-up, meant for SGD) blows the class scores up.
                optimizer="AdamW", lr0=step, warmup_bias_lr=0.0,
            )
            return model

        try:
            model = fit(device)
        except Exception as err:  # a GPU failure mid-round shouldn't waste the week
            if device == "cpu":
                raise
            print(f"Training on {device} failed ({err}); starting again on the CPU", flush=True)
            entry["gpu_error"] = str(err)[:300]
            device = entry["device"] = "cpu"
            model = fit(device)
        entry["train_minutes"] = round((time.time() - t0) / 60, 1)
        best = Path(model.trainer.last if small else model.trainer.best)
        if not best.exists():
            best = Path(model.trainer.last)

        # After: the exported model, run the way the service will run it.
        status(stage="exporting")
        candidate = export_openvino(best, args.imgsz, work / "models" / f"candidate-{n}")
        status(stage="scoring the new model")
        everything = run_model(candidate, evals, work)
        after_found = animals_only(everything)
        entry["after"] = {
            "model": f"trained-{n}",
            **metrics(best_scores(after_found), evals, args.threshold),
            **naming(after_found, evals, names, args.threshold),
            "others": others_score(everything, evals, kinds, args.threshold),
            "clear": clear_lines(everything, evals, kinds, args.threshold),
        }
        animal_names = [x for x in names if x not in (GENERIC, *OTHERS)]
        write_json(candidate / "id.json", {"names": animal_names, "sure": entry["after"]["sure"],
                                           "per_name": entry["after"]["names"],
                                           "clear": entry["after"]["clear"], "round": n})
        print("After:", entry["after"], flush=True)

        _stop["hold"] = True  # from here a stop waits: the round finishes and is recorded as it is
        if _stop["asked"]:
            raise Stopped
        if better(entry["before"], entry["after"]) and not args.no_promote:
            final = work / "models" / f"trained-{n}"
            shutil.rmtree(final, ignore_errors=True)
            candidate.rename(final)
            write_text_atomic(work / "models" / "current.txt", final.name)
            entry.update(promoted=True, model_dir=str(final))
            prune_models(work / "models", keep=final.name)
        else:
            entry["kept_candidate"] = str(candidate) if args.no_promote else None
            if not args.no_promote:
                shutil.rmtree(candidate, ignore_errors=True)
        shutil.rmtree(tdir / "data", ignore_errors=True)
        shutil.rmtree(best.parent, ignore_errors=True)  # checkpoints; best.pt lives on in the model folder
        entry["minutes"] = round((time.time() - started) / 60, 1)
        history.append(entry)
        write_json(history_path, history)
        status(state="done", stage="promoted" if entry["promoted"] else "kept the current model", finished=datetime.now().isoformat(timespec="seconds"))
        print("Round", n, "promoted" if entry["promoted"] else "not promoted", flush=True)
        return 0
    except Stopped:
        _stop["hold"] = True  # a second stop request can't cut the tidying short
        print("Round", n, "stopped", flush=True)
        for leftover in (work / "models" / f"candidate-{n}", tdir / "data", tdir / "runs" / f"round-{n}"):
            shutil.rmtree(leftover, ignore_errors=True)
        entry.update(stopped=True, promoted=False, minutes=round((time.time() - started) / 60, 1))
        history.append(entry)
        write_json(history_path, history)
        status(state="stopped", stage="stopped", finished=datetime.now().isoformat(timespec="seconds"))
        return 0
    except Exception as err:  # noqa: BLE001
        traceback.print_exc()
        entry["error"] = str(err)[:500]
        entry["minutes"] = round((time.time() - started) / 60, 1)
        history.append(entry)
        write_json(history_path, history)
        status(state="error", stage=str(err)[:300], finished=datetime.now().isoformat(timespec="seconds"))
        return 1


def write_text_atomic(path: Path, text: str) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def prune_models(models: Path, keep: str, count: int = 3) -> None:
    """Keep the newest few trained models (to roll back by editing current.txt)."""
    trained = sorted(
        (p for p in models.glob("trained-*") if p.is_dir() and p.name.split("-")[-1].isdigit()),
        key=lambda p: int(p.name.split("-")[-1]),
    )
    for p in trained[:-count]:
        if p.name != keep:
            shutil.rmtree(p, ignore_errors=True)
    for p in models.glob("candidate-*"):
        shutil.rmtree(p, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(run(parse_args()))
