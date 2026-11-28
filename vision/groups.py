"""Repeat visitors: which unknown animals look like the same one, seen again and again.

Run as its own process (python groups.py), so its memory is given back when it's done. A
general image model (DINOv2 small) turns the animal's box in each photo into numbers; photos
that look alike are grouped. Groups are shown only if the same grouping, tried on the
animals you have already named, keeps them apart: nothing is guessed on trust. The result is
written to NW_WORK/groups/result.json for the vision page. People are never grouped.
"""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sys
import urllib.request

import numpy as np
from PIL import Image

import photos

WORK = Path(os.environ.get("NW_WORK", "/work"))
DATASET = Path(os.environ.get("NW_DATASET", "/dataset"))
# DINOv2 small (Meta, Apache 2.0), the ONNX export on Hugging Face, pinned to one version.
MODEL_URL = (
    "https://huggingface.co/onnx-community/dinov2-small/resolve/"
    "8b1f705a3a7f6f062f6bdd21986c1583d3ef105d/onnx/model.onnx"
)
MODEL_SHA256 = "f22797eabf810a75e41de68d378541ebea372122b25c4ce3ef25ff618250c20a"
MODEL_MB = 89
SIDE = 224
MEAN, STD = (0.485, 0.456, 0.406), (0.229, 0.224, 0.225)
VISIT_GAP = 600  # seconds: photos of one name on one camera closer than this are one visit
MAX_VISITS = 800  # newest first: grouping takes the cube of this
RIGHT = 0.95  # on your named animals, this share of grouped visits must be with their own kind
MIN_GROUPED = 15  # ...measured on at least this many
GROUP_VISITS, GROUP_DAYS = 3, 2  # an unknown is a repeat visitor from here


def model_path(work: Path = WORK) -> Path:
    return work / "groups" / "dinov2-small.onnx"


def fetch_model(work: Path = WORK, url: str = MODEL_URL, sha256: str = MODEL_SHA256) -> Path:
    """The model file, downloaded once and kept only if it is exactly the expected one."""
    target = model_path(work)
    if target.is_file():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_suffix(".part")
    seen = hashlib.sha256()
    try:
        with urllib.request.urlopen(url, timeout=60) as response, part.open("wb") as out:
            while chunk := response.read(1 << 20):
                seen.update(chunk)
                out.write(chunk)
        if seen.hexdigest() != sha256:
            raise RuntimeError("the downloaded model is not the expected file")
        part.replace(target)
    finally:
        part.unlink(missing_ok=True)
    return target


def animal_box(meta: dict) -> list[float] | None:
    """Where the animal is (0-1): drawn by you, else the detector's, else the AI's."""
    if box := photos._box(meta.get("user_box")):
        return box
    detector = meta.get("detector") or {}
    size, boxes = detector.get("size") or [], detector.get("boxes") or []
    if len(size) == 2 and all(size) and boxes and (box := photos._box(boxes[0].get("box"))):
        return [box[0] / size[0], box[1] / size[1], box[2] / size[0], box[3] / size[1]]
    return photos._box(meta.get("ai_box"))


def crop(jpg: Path, box: list[float]) -> Image.Image | None:
    """The animal with a little around it, squared and sized for the model."""
    with Image.open(jpg) as im:
        w, h = im.size
        x1, y1, x2, y2 = box[0] * w, box[1] * h, box[2] * w, box[3] * h
        if x2 - x1 < 24 or y2 - y1 < 24:
            return None
        side = max(x2 - x1, y2 - y1) * 1.1
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
        area = (round(cx - side / 2), round(cy - side / 2), round(cx + side / 2), round(cy + side / 2))
        return im.convert("RGB").crop(area).resize((SIDE, SIDE), Image.BICUBIC)


def load_embedder(path: Path):
    """image -> numbers, on the CPU (a few hundred photos take a minute or two)."""
    import openvino  # noqa: PLC0415

    compiled = openvino.Core().compile_model(str(path), "CPU")

    def embed(image: Image.Image) -> np.ndarray:
        pixels = (np.asarray(image, dtype=np.float32) / 255 - MEAN) / STD
        out = np.asarray(compiled(pixels.transpose(2, 0, 1)[None].astype(np.float32))[compiled.output(0)])
        return out[0, 0] if out.ndim == 3 else out[0]  # the summary token

    return embed


def unit(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return v / n if n else v


def visits(rows: list[dict]) -> list[list[dict]]:
    """Photos of one name on one camera, close together in time, are one visit (otherwise a
    burst of near-identical frames would prove anything)."""
    out: list[list[dict]] = []
    last: dict[tuple, tuple[float, list[dict]]] = {}
    for r in sorted(rows, key=lambda r: r["time"]):
        try:
            at = datetime.fromisoformat(r["time"]).timestamp()
        except ValueError:
            continue
        key = (r["name"].lower(), r["camera"])
        if key in last and at - last[key][0] <= VISIT_GAP:
            visit = last[key][1]
            visit.append(r)
        else:
            visit = [r]
            out.append(visit)
        last[key] = (at, visit)
    return out


def merges(vectors: np.ndarray) -> list[tuple[float, int, int]]:
    """Average-linkage clustering: (likeness, kept, absorbed), the most alike pair first."""
    n = len(vectors)
    if n < 2:
        return []
    sums = vectors.astype(np.float64).copy()
    count = np.ones(n)
    like = sums @ sums.T
    np.fill_diagonal(like, -np.inf)
    out = []
    for _ in range(n - 1):
        a, b = divmod(int(np.argmax(like)), n)
        a, b = min(a, b), max(a, b)
        out.append((float(like[a, b]), a, b))
        sums[a] += sums[b]
        count[a] += count[b]
        row = (sums @ sums[a]) / (count * count[a])
        row[np.isneginf(like[a])] = -np.inf  # absorbed earlier
        row[[a, b]] = -np.inf
        like[a, :] = like[:, a] = row
        like[b, :] = like[:, b] = -np.inf
    return out


def cut(n: int, steps: list[tuple[float, int, int]], threshold: float) -> list[list[int]]:
    groups = {i: [i] for i in range(n)}
    for likeness, a, b in steps:
        if likeness < threshold:
            break
        groups[a] += groups.pop(b)
    return list(groups.values())


def agreement(groups: list[list[int]], names: list[str]) -> tuple[int, int, float]:
    """Of the visits that ended up in a group: how many sit with their own animal (the
    group's most common one), and that share averaged over animals, so a rare animal
    swallowed by a common one counts in full."""
    per: dict[str, list[int]] = {}
    for members in groups:
        if len(members) < 2:
            continue
        found = [names[i] for i in members]
        most = max(set(found), key=found.count)
        for name in found:
            tally = per.setdefault(name, [0, 0])
            tally[0] += name == most
            tally[1] += 1
    right = sum(t[0] for t in per.values())
    grouped = sum(t[1] for t in per.values())
    average = sum(t[0] / t[1] for t in per.values()) / len(per) if per else 0.0
    return right, grouped, average


def prove(vectors: np.ndarray, names: list[str]) -> dict:
    """The loosest likeness at which your named animals still stay apart."""
    if len(set(names)) < 2:
        return {"ok": False, "reason": "It needs at least two animals you have named to check itself against."}
    groups = {i: [i] for i in range(len(names))}
    best = None
    for likeness, a, b in merges(vectors):
        groups[a] += groups.pop(b)
        right, grouped, average = agreement(list(groups.values()), names)
        if grouped < MIN_GROUPED:
            continue
        if right / grouped < RIGHT or average < RIGHT:
            break
        # Named animals must really have been told apart, not just one animal grouped.
        if len({names[m[0]] for m in groups.values() if len(m) > 1}) >= 2:
            best = {"ok": True, "threshold": likeness, "right": right, "grouped": grouped}
    return best or {
        "ok": False,
        "reason": "Tried on the animals you have named, it could not keep them apart well enough, so no groups are shown.",
    }


def analyse(rows: list[dict], vector_of) -> dict:
    """rows: animal photos (photos.Photos.rows); vector_of(row) -> numbers or None."""

    def embedded(chosen: list[dict]) -> tuple[list[list[dict]], np.ndarray]:
        kept, vectors = [], []
        for visit in sorted(visits(chosen), key=lambda v: v[-1]["time"], reverse=True):
            if len(kept) >= MAX_VISITS:
                break
            found = [(r, v) for r in visit if (v := vector_of(r)) is not None]
            if found:
                kept.append([r for r, _v in found])
                vectors.append(unit(np.mean([unit(v) for _r, v in found], axis=0)))
        return kept, np.array(vectors)

    unknown = lambda r: r["name"].lower().startswith("unknown ")  # noqa: E731
    animals = [r for r in rows if r["animal"]]
    named, vectors = embedded([r for r in animals if r["answered"] and not unknown(r)])
    proof = prove(vectors, [v[0]["name"] for v in named]) if named else prove(vectors, [])
    proof["visits"] = len(named)
    out = []
    if proof["ok"]:
        for kind in sorted({r["name"] for r in animals if unknown(r)}):
            found, vectors = embedded([r for r in animals if r["name"] == kind])
            for members in cut(len(found), merges(vectors), proof["threshold"]):
                seen = [r for i in members for r in found[i]]
                days = {r["time"][:10] for r in seen}
                if len(members) >= GROUP_VISITS and len(days) >= GROUP_DAYS:
                    seen.sort(key=lambda r: r["time"], reverse=True)
                    out.append(
                        {
                            "kind": kind,
                            "visits": len(members),
                            "days": len(days),
                            "photos": [{"day": r["day"], "id": r["id"]} for r in seen],
                        }
                    )
    out.sort(key=lambda g: -g["visits"])
    return {"proof": proof, "groups": out, "unknown_photos": sum(unknown(r) for r in animals)}


def write(work: Path, result: dict) -> None:
    target = work / "groups" / "result.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(result), encoding="utf-8")
    tmp.replace(target)


def run(work: Path = WORK, dataset: Path = DATASET, embed=None) -> dict:
    if embed is None:
        embed = load_embedder(fetch_model(work))
    cache: dict[str, np.ndarray | None] = {}

    def vector_of(r: dict):
        if r["id"] not in cache:
            cache[r["id"]] = None
            meta = photos.read_record(dataset / r["day"] / f"{r['id']}.json")
            box = animal_box(meta or {})
            try:
                image = crop(dataset / r["day"] / f"{r['id']}.jpg", box) if box else None
            except OSError:
                image = None
            if image is not None:
                cache[r["id"]] = embed(image)
        return cache[r["id"]]

    rows = photos.Photos(dataset, work / "thumbs").rows()
    result = analyse(rows, vector_of)
    result["at"] = datetime.now().isoformat(timespec="seconds")
    write(work, result)
    return result


if __name__ == "__main__":
    try:
        run()
    except Exception as err:  # noqa: BLE001 - the page says what went wrong
        write(WORK, {"error": str(err)[:300], "at": datetime.now().isoformat(timespec="seconds")})
        sys.exit(1)
