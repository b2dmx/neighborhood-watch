"""The local detector: what it sees and names, and answers given on its own page."""
from __future__ import annotations

import logging
import asyncio
from datetime import datetime, timedelta
import re
import time
from typing import Any
import aiohttp

from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .. import dataset, logic
from ..const import (
    CONF_DETECTOR_MIN,
    DISAGREE_MIN,
    LOCAL_INFO_SECONDS,
    CLEAR_ANIMAL_MAX,
    EARLY_MIN_PHOTOS,
    LOCAL_HIGH,
    LOCAL_MEDIUM,
    TINY_ANIMAL,
    DOMAIN,
    WAKE_EVERY,
    SEEN_MIN,
    CONF_DETECTOR_URL,
    EMPTY_REASONS,
)
from .files import _dt, _iso, save_reference
from .models import Check

_LOGGER = logging.getLogger(__package__)


_FOLDER = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")  # a day folder of saved photos


def _tiny(det: dict[str, Any]) -> bool:
    """The animal it named covers too little of the picture (unknown sizes count as big)."""
    size = det.get("size") or [None, None]
    box = (det.get("boxes") or [{}])[0].get("box")
    if not (box and len(box) == 4 and size[0] and size[1]):
        return False
    return (box[2] - box[0]) * (box[3] - box[1]) < TINY_ANIMAL * size[0] * size[1]


class LocalMixin:
    """The local detector: what it sees and names, and answers given on its own page. Part of WatchEngine."""

    def _canon(self, answer: str) -> tuple[str, str | None]:
        """What a typed or picked answer names: (the name a photo is labelled with, the reason
        when it was "nothing" because of a person, a car, leaves...)."""
        answer = answer.strip()
        reason = next((r for r in EMPTY_REASONS if r.lower() == answer.lower()), None)
        if reason or answer.lower() in ("nothing", "none"):
            return logic.NOTHING, reason
        if logic.is_unknown(answer):
            return answer.title(), None
        new = self.animal_by_name(answer)
        if new is None:
            # Any other animal (a groundhog, a heron): labelled for training, not tracked.
            listed = {w.lower(): w for w in self.wildlife}
            return listed.get(answer.lower()) or answer.title(), None
        return new.name, None

    async def _pull_marks(self) -> None:
        """Boxes and names given on the detector's own page (its Photos tool): fetched from its
        inbox, applied as if they were answers given here, and then acknowledged, which takes
        them out of the inbox. The detector can't write to the saved photos itself."""
        url = self._detector_url()
        if not url or self._pulling:
            return
        self._pulling = True
        try:
            session = async_get_clientsession(self.hass)
            async with asyncio.timeout(15):
                async with session.get(f"{url}/inbox") as response:
                    body = await response.json() if response.status == 200 else None
            items = body.get("items") if isinstance(body, dict) else None
            applied = []
            for item in items or []:
                try:
                    if await self._apply_mark(item):
                        applied.append({"id": item["id"], "time": item.get("time", 0)})
                except Exception as err:  # noqa: BLE001 - one bad item must not hold up the rest
                    _LOGGER.debug("Photo mark from the detector not applied: %s", err)
            if applied:
                async with asyncio.timeout(15):
                    await session.post(f"{url}/inbox/ack", json={"applied": applied})
            await self._pull_boxes(session, url)
        except (TimeoutError, aiohttp.ClientError, ValueError):
            return  # the detector is away: its inbox keeps everything for the next check
        finally:
            self._pulling = False

    async def _pull_boxes(self, session: aiohttp.ClientSession, url: str) -> None:
        """The answered photos the detector's training can't use until somebody boxes them
        (its /boxes; an older detector has none)."""
        async with asyncio.timeout(60):  # the first listing reads every saved photo
            async with session.get(f"{url}/boxes") as response:
                if response.status != 200:
                    return
                body = await response.json()
        if not isinstance(body, dict) or not isinstance(body.get("items"), list):
            return
        listed = [
            {key: str(item.get(key) or "") for key in ("id", "day", "name", "camera", "time", "why")}
            for item in body["items"]
            if isinstance(item, dict)
        ]
        # These two name a file: plain names only.
        listed = [i for i in listed if i["id"].isalnum() and _FOLDER.fullmatch(i["day"])]
        waiting = [i for i in listed if i["id"] not in self._boxes_done]
        self._boxes_done &= {i["id"] for i in listed}  # forgotten once its list has caught up
        try:
            total = int(body.get("total"))
        except (TypeError, ValueError):
            total = len(body["items"])
        total = max(len(waiting), total - (len(body["items"]) - len(waiting)))
        if (waiting, total) != (self.need_box, self.need_box_total):
            self.need_box, self.need_box_total = waiting, total
            self._notify()

    def need_box_view(self, limit: int = 20) -> dict[str, Any]:
        """The card's "Needs a box" list: how many wait, and the newest of them."""
        if not self._detector_url():
            return {"total": 0, "items": []}
        return {
            "total": self.need_box_total,
            "items": [
                {
                    "id": i["id"], "name": i["name"], "time": i["time"],
                    **({"why": i["why"]} if i["why"] else {}),
                    "where": self.cameras[i["camera"]].name if i["camera"] in self.cameras else i["camera"],
                }
                for i in self.need_box[:limit]
            ],
        }

    def photo_day(self, sid: str) -> str | None:
        """The folder of a photo the card can ask for: a sighting's, or one waiting for a box."""
        row = self.find_sighting(sid, None)
        if row is not None and row.get("day"):
            return row["day"]
        return next((i["day"] for i in self.need_box if i["id"] == sid), None)

    async def _apply_mark(self, item: dict[str, Any]) -> bool:
        """One box and/or name from the detector's Photos tool. True when it is dealt with (also
        when the photo is gone), False when it should be tried again (the photo folder is away)."""
        sid, day = str(item.get("id") or ""), str(item.get("day") or "")
        if not sid or not day:
            return True
        record = self.dataset_root / day / f"{sid}.json"
        if not await self.hass.async_add_executor_job(record.is_file):
            return True
        row = self.find_sighting(sid, None)
        if item.get("reference") and not await self._reference_from(item, day, sid):
            return False
        if item.get("clear_box") or item.get("box") or item.get("skip_box"):
            box = None if item.get("clear_box") else item.get("box")
            skip = bool(item.get("skip_box")) and box is None
            if (await self.async_mark(sid, box, skip=skip, day=day))["marked"] is None:
                return False
        answer = str(item.get("answer") or "").strip()
        if answer:
            if row is not None:
                await self.async_correct(sid, None, answer)
            else:  # an old photo, or one added by hand: its record is all there is to answer
                name, reason = self._canon(answer)
                async with self._lock:
                    if not await self.hass.async_add_executor_job(
                        dataset.set_label, self.dataset_root, day, sid, name, "corrected", reason
                    ):
                        return False
        return True

    async def _reference_from(self, item: dict[str, Any], day: str, sid: str) -> bool:
        """A saved photo picked on the detector's page as an animal's reference photo."""
        animal = self.animal_by_name(str(item.get("reference")))
        if animal is None:
            return True
        cut = await self.hass.async_add_executor_job(
            dataset.read_box, self.dataset_root, day, sid, item.get("reference_box")
        )
        if cut is None:
            return True
        try:
            await self.hass.async_add_executor_job(save_reference, cut, self.reference_path(animal))
        except OSError as err:
            _LOGGER.warning("%s: the reference photo wasn't saved: %s", animal.name, err)
            return False
        await self.hass.async_add_executor_job(self._scan_references)
        self._notify()
        return True

    async def _detect(self, frame: bytes) -> dict[str, Any] | None:
        """Ask the local detector (MegaDetector) what's in the frame; None if it's not set up
        or doesn't answer. Never blocks a check."""
        url = self._detector_url()
        if not url:
            return None
        stats = self.data.setdefault("detector", {})
        try:
            async with asyncio.timeout(10):
                response = await async_get_clientsession(self.hass).post(
                    f"{url}/detect", data=frame, headers={"Content-Type": "image/jpeg"}
                )
                response.raise_for_status()
                body = await response.json()
            found = body.get("detections") or []

            def best(label: str) -> float:
                return max((d["confidence"] for d in found if d.get("label") == label), default=0.0)

            result = {
                "animal": best("animal"),
                "person": best("person"),
                "vehicle": best("vehicle"),
                "boxes": [d for d in found if d.get("label") == "animal"][:3],
                "ms": body.get("ms"),
                "device": body.get("device"),
                "size": [body.get("width"), body.get("height")],
            }
            top = result["boxes"][0] if result["boxes"] else {}
            if result["person"] or result["vehicle"]:
                info = await self._local_info(url)
                if info.get("clear"):
                    result.update(clear_from=info["clear"], model=info.get("model"))
            if top.get("name"):  # a model trained on your animals: it names what it found
                info = await self._local_info(url)
                result.update(
                    name=top["name"],
                    # Its score for this name (an older service only has the box's score).
                    name_confidence=top.get("name_confidence", top.get("confidence", 0.0)),
                    sure_from=(info.get("sure") or {}).get(top["name"]),
                    accuracy=self._accuracy((info.get("accuracy") or {}).get(top["name"])),
                    model=info.get("model"),
                )
        except Exception as err:  # noqa: BLE001 - a bad reply counts as no answer
            _LOGGER.info("Local detector gave no answer: %s", err)
            stats["last_error"] = str(err)[:200] or type(err).__name__
            self._helper_result("detector", stats["last_error"])
            return None
        stats.pop("last_error", None)
        self._helper_result("detector", None)
        return result

    def _wake_detector(self) -> None:
        """Have the detector loaded before a picture reaches it (loading takes seconds)."""
        url = self._detector_url()
        if not url:
            return
        self._woken = time.monotonic()

        async def wake() -> None:
            try:
                async with asyncio.timeout(10):
                    async with async_get_clientsession(self.hass).get(f"{url}/wake") as response:
                        await response.read()
            except Exception as err:  # noqa: BLE001 - an older service, or it's away
                _LOGGER.debug("The local detector wasn't woken: %s", err)

        self.entry.async_create_background_task(self.hass, wake(), f"{DOMAIN} wake detector")

    def _keep_detector_awake(self) -> None:
        """In watch hours it stays loaded, so no check waits for it to start."""
        if self.is_night() and time.monotonic() - getattr(self, "_woken", 0.0) >= WAKE_EVERY:
            self._wake_detector()

    @staticmethod
    def _accuracy(score: Any) -> float | None:
        """[right, test photos] as a share; None when measured on too few."""
        try:
            right, photos = score
            return round(right / photos, 3) if photos >= EARLY_MIN_PHOTOS else None
        except (TypeError, ValueError, ZeroDivisionError):
            return None

    async def _local_info(self, url: str) -> dict[str, Any]:
        """What the served model can name and from which confidence each name is trusted
        (the vision service's /health), remembered for a few minutes."""
        cached = getattr(self, "_local_cache", None)
        if cached and cached[2] == url and time.monotonic() < cached[0]:
            return cached[1]
        known = cached[1] if cached and cached[2] == url else {}
        try:
            async with asyncio.timeout(5):
                response = await async_get_clientsession(self.hass).get(f"{url}/health")
                response.raise_for_status()
                body = await response.json()
            if not isinstance(body, dict):
                raise ValueError("not an object")
            info = {
                "model": body.get("model"),
                "names": body.get("names") or [],
                "sure": body.get("sure") or {},
                "clear": body.get("clear") or {},
                "accuracy": body.get("accuracy") or {},
            }
            self._local_cache = (time.monotonic() + LOCAL_INFO_SECONDS, info, url)
        except Exception:  # noqa: BLE001 - one hiccup: what was known stands, asked again in 30 s
            info = known
            self._local_cache = (time.monotonic() + 30, info, url)
        return info

    def _only_others(self, det: dict[str, Any] | None) -> list[str]:
        """"person" / "vehicle" when the trained model has proved that what it sees is only
        that: scored at or above that kind's line, and no animal found. Otherwise empty."""
        if not det or det["animal"] >= min(CLEAR_ANIMAL_MAX, float(self.options.get(CONF_DETECTOR_MIN, 0.2))):
            return []
        lines = det.get("clear_from") or {}
        return [
            kind
            for kind in ("person", "vehicle")
            if lines.get(kind) is not None and det[kind] >= float(lines[kind])
        ]

    def _seen(self, det: dict[str, Any] | None, v: logic.Verdict) -> list[str]:
        """People and vehicles the detector saw where no animal was named."""
        if not det or v.animal != logic.NOTHING:
            return []
        return [kind for kind in ("person", "vehicle") if det.get(kind, 0.0) >= SEEN_MIN]

    def _trusts(self, det: dict[str, Any]) -> bool:
        """Whether its name for this picture stands on its own: past the name's proved line,
        scored at least LOCAL_MEDIUM, and the animal big enough to judge."""
        line = det.get("sure_from")
        conf = float(det.get("name_confidence") or 0.0)
        return line is not None and conf >= max(float(line), LOCAL_MEDIUM) and not _tiny(det)

    def _local_name(self, det: dict[str, Any] | None) -> str | None:
        """The animal the local model sees, when it is fit to back up or question another's
        answer: a score of at least a half, on an animal big enough to judge."""
        name = str((det or {}).get("name") or "").lower()
        if not name or name == "animal" or _tiny(det) or float(det.get("name_confidence") or 0.0) < 0.5:
            return None
        return name

    def _local_verdict(self, det: dict[str, Any] | None, *, sure_only: bool) -> logic.Verdict | None:
        """The trained model's answer as a verdict. sure_only: only a name it has proved it
        gets right (at or above that name's line, see _trusts) and that needs no double-check: never a
        priority, always-strict, long-absent or missing animal. Otherwise any name it gave
        (for when no AI answered), sure or not."""
        if not det or not det.get("name"):
            return None
        name = str(det["name"])
        conf = float(det.get("name_confidence") or 0.0)
        if name.lower() == "animal" or det["animal"] < float(self.options.get(CONF_DETECTOR_MIN, 0.2)):
            return None
        sure = self._trusts(det)
        animal = self.animal_by_name(name)
        if sure_only:
            if not sure:
                return None
            if animal and (animal.priority or animal.always_strict or self.missing_mode(animal)):
                return None
            if name.lower() in self.strict_keys():
                return None
        display = animal.name if animal else name
        if sure:
            level = logic.HIGH if conf >= LOCAL_HIGH else logic.MEDIUM
        else:
            level = logic.MEDIUM if conf >= 0.5 and not _tiny(det) else logic.LOW
        # Filling in for the AI: an animal that needs two models to agree (priority,
        # always-strict, long-absent, missing) is shown, but not counted until someone confirms.
        needs_check = bool(
            (animal and (animal.priority or animal.always_strict or self.missing_mode(animal)))
            or name.lower() in self.strict_keys()
        )
        if needs_check:
            level = logic.LOW
        box = None
        size = det.get("size") or [None, None]
        top = (det.get("boxes") or [{}])[0].get("box")
        if top and size[0] and size[1]:
            box = (top[0] / size[0], top[1] / size[1], top[2] / size[0], top[3] / size[1])
        return logic.Verdict(
            animal=display,
            confidence=level,
            pattern="na",
            description="",
            priority_candidate=animal.name if animal and animal.priority else "",
            first_look_said=f"local:{name.lower()}|{round(conf, 3)}",
            second_opinion_said="",
            named=(name.lower(),),
            unchecked=needs_check,
            box=box,
        )

    def _log_local(self, det: dict[str, Any], v: logic.Verdict, *, used: bool, now: datetime) -> None:
        """What the trained model named next to the final answer, for the Detector tab."""
        if not det.get("name"):
            return
        rows = self.data.setdefault("local", {}).setdefault("log", [])
        rows.append(
            {
                "time": _iso(now),
                "local": det["name"],
                "confidence": round(float(det.get("name_confidence") or 0.0), 3),
                "sure": self._trusts(det),
                "used": used,
                "answer": v.animal,
            }
        )
        del rows[:-1000]

    def local_week(self) -> list[dict[str, Any]]:
        """The trained model's names over the last 7 days."""
        since = dt_util.utcnow() - timedelta(days=7)
        rows = self.data.get("local", {}).get("log", [])
        return [r for r in rows if (_dt(r.get("time")) or since) >= since]

    def _score_detector(self, v: logic.Verdict, det: dict[str, Any], now: datetime) -> None:
        """Shadow statistics: does the detector agree with the AI about whether an animal
        is there? A "miss" (AI found an animal, detector didn't) is what must be ~0 before
        empty frames may skip the AI."""
        if v.animal == logic.NO_ANSWER:
            return
        threshold = float(self.options.get(CONF_DETECTOR_MIN, 0.2))
        ai_animal = v.animal != logic.NOTHING and v.animal.lower() not in logic.NOT_VISITORS
        det_animal = det["animal"] >= threshold
        kind = (
            "agree" if ai_animal == det_animal else "miss" if ai_animal else "extra"
        )
        rows = self.data.setdefault("detector", {}).setdefault("log", [])
        rows.append(
            {"time": _iso(now), "ai": f"{v.animal} / {v.confidence}", "detector": round(det["animal"], 3), "kind": kind}
        )
        del rows[:-500]

    def _detector_disagrees(self, check: Check) -> bool:
        """An AI looked and was sure nothing is there, but the local detector saw an animal."""
        det, v = check.detector, check.verdict
        if not det or check.models.startswith("Local") or v.animal != logic.NOTHING or v.confidence != logic.HIGH:
            return False
        return float(det.get("animal") or 0.0) >= max(DISAGREE_MIN, float(self.options.get(CONF_DETECTOR_MIN, 0.2)))

    def _detector_url(self) -> str:
        return (self.options.get(CONF_DETECTOR_URL) or "").strip().rstrip("/")

    @property
    def detector_url(self) -> str:
        return self._detector_url()

    def detector_week(self) -> list[dict[str, Any]]:
        """The detector's answers compared with the AI's over the last 7 days."""
        since = dt_util.utcnow() - timedelta(days=7)
        rows = self.data.get("detector", {}).get("log", [])
        return [r for r in rows if (_dt(r.get("time")) or since) >= since]
