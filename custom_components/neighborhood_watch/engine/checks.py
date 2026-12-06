"""When a camera is checked, and what happens with the answer."""
from __future__ import annotations

import logging
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from statistics import median
import time
from typing import Any
from uuid import uuid4

from homeassistant.const import STATE_ON
from homeassistant.core import Event, EventStateChangedData, callback
from homeassistant.helpers.sun import is_up
from homeassistant.util import dt as dt_util

from .. import logic
from ..const import (
    TIMINGS_KEPT,
    CONF_DATASET,
    CONF_DETECTOR_MIN,
    CONF_DETECTOR_MODE,
    CONF_LOCAL_NAMING,
    LOCAL_FIRST,
    LOCAL_OFF,
    DETECTOR_SKIP,
    CONF_ALWAYS,
    CONF_NIGHT_END,
    CONF_NIGHT_START,
    CONF_ON_CAMERA_MINUTES,
    CONF_USE_DARK,
    DOMAIN,
    EVENT_SIGHTING,
)
from .files import _dt, _iso, _rotate_and_write, _write_frames, async_snapshot, from_stream
from .models import CameraConfig, Check, Frame, Send

_LOGGER = logging.getLogger(__package__)


class ChecksMixin:
    """When a camera is checked, and what happens with the answer. Part of WatchEngine."""

    def is_night(self) -> bool:
        """Watch hours. Watch all day, or any animal in missing mode, watches around the clock."""
        if self.options.get(CONF_ALWAYS) or self.any_missing_mode():
            return True
        now = dt_util.now()
        start = dt_util.parse_time(self.options.get(CONF_NIGHT_START, "20:00:00"))
        end = dt_util.parse_time(self.options.get(CONF_NIGHT_END, "08:00:00"))
        dark = not is_up(self.hass)
        return logic.is_night(now.time(), start, end, dark, self.options.get(CONF_USE_DARK, True))

    @callback
    def _on_trigger(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if new is None or new.state != STATE_ON or old is None or old.state != "off":
            return
        for slug in self._trigger_map.get(event.data["entity_id"], []):
            self._queue_check(slug)

    @callback
    def _on_interval(self, slug: str, _now: datetime) -> None:
        self._queue_check(slug)

    @callback
    def _queue_check(self, slug: str) -> None:
        if not self.is_night():
            return
        if slug not in self._queued:
            self._queued.add(slug)
            self.entry.async_create_task(self.hass, self._run(slug), f"{DOMAIN} check {slug}")

    async def _run(self, slug: str) -> None:
        """Checks wait their turn on the lock (first come, first served)."""
        try:
            await self.async_check(slug)
        except Exception:  # noqa: BLE001 - one bad check must not stop the watch
            _LOGGER.exception("Check for %s failed", slug)
        finally:
            self._queued.discard(slug)

    def _cooldown_open(self, cam: CameraConfig, now: datetime) -> bool:
        state = self.camera_state(cam.slug)
        last_noteworthy = (state.get("last_noteworthy") or "").lower()
        last_was_priority = any(
            a.priority and a.key == last_noteworthy for a in self.animals.values()
        )
        window = logic.cooldown_window(cam.cooldown, last_was_priority, self.any_missing_mode())
        reopeners = [_dt(self.camera_state(s).get("last_check")) for s in cam.reopened_by]
        return logic.may_check(now, _dt(state.get("last_check")), window, reopeners)

    def _skipped(self, cam: CameraConfig) -> str | None:
        for entity_id in cam.skip_when:
            state = self.hass.states.get(entity_id)
            if state and state.state == STATE_ON:
                return entity_id
        return None

    async def async_check(self, slug: str, force: bool = False) -> dict[str, Any] | None:
        """Check one camera. `force` ignores the cooldown and the skip sensors.

        The snapshot is taken, the detector asked and the AI asked as soon as the camera
        triggers; only the recording waits for other cameras' checks.
        """
        async with self._camera_locks.setdefault(slug, asyncio.Lock()):
            cam = self.cameras.get(slug)
            if cam is None:
                return None
            now = dt_util.utcnow()
            if not force:
                if not self._cooldown_open(cam, now):
                    _LOGGER.debug("%s: in cooldown", cam.name)
                    return None
                if skipper := self._skipped(cam):
                    _LOGGER.debug("%s: skipped, %s is on", cam.name, skipper)
                    return None
            self.camera_state(slug)["last_check"] = _iso(now)
            started = time.monotonic()
            timing: dict[str, float] = {}
            guess, early, telling = "", [], None

            def took(step: str, since: float) -> float:
                timing[step] = round(time.monotonic() - since, 1)
                return time.monotonic()

            self._wake_detector()  # it loads while the picture is taken

            # A failed snapshot STOPS the check: the AI must never judge an old photo.
            try:
                content = await async_snapshot(self.hass, cam.camera)
                www_error = await self.hass.async_add_executor_job(
                    _write_frames, self.frame_path(slug), self.www_path(slug), content
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("%s: snapshot failed, check stopped: %s", cam.name, err)
                self.camera_state(slug)["last"] = {
                    "animal": None,
                    "error": f"Snapshot failed: {err}",
                    "time": _iso(now),
                }
                self._save()
                self._notify()
                return None
            self.frames[slug] = Frame(content, now)
            if www_error:
                _LOGGER.warning("%s: notification picture not saved: %s", cam.name, www_error)

            mark = took("photo", started)
            if from_stream(self.hass, cam.camera):
                timing["stream"] = 1
            detector = await self._detect(content)
            mark = took("local", mark)
            skip = (
                detector is not None
                and self.options.get(CONF_DETECTOR_MODE) == DETECTOR_SKIP
                and detector["animal"] < float(self.options.get(CONF_DETECTOR_MIN, 0.2))
                and not self.any_missing_mode()  # in missing mode the AI always looks
            )
            if skip:
                verdict = logic.Verdict(logic.NOTHING, logic.HIGH, "na", "", "", "", "")
                models = "Local detector (no animal)"
            else:
                guess, early = self._early_sends(cam, detector, now)
                if early:  # sent alongside the AI's turn, not before it
                    telling = self.entry.async_create_task(self.hass, self._deliver(early), f"{DOMAIN} early alert")
                verdict, models = await self._name(cam, detector)
                if not models.startswith("Local model"):
                    took("ai", mark)
            if detector is not None:
                self._log_local(detector, verdict, used=models.startswith("Local model"), now=now)
            check = Check(cam, verdict, models, content, now, detector=detector)
            async with self._lock:
                sends = await self._record(check)
            took("total", started)
            self._log_timing(slug, timing, models, guess if early else "")
        if self.options.get(CONF_DATASET, True):  # its small picture is ready before anyone looks
            self.entry.async_create_background_task(
                self.hass,
                self.async_warm(dt_util.as_local(now).date().isoformat(), self.camera_state(slug)["last"]["id"], ("crop", "")),
                f"{DOMAIN} picture",
            )
        # Phones are told after the locks are released: a slow notify service must not
        # hold up the next check.
        if telling is None:
            await self._deliver(sends)
        else:
            await telling
            await self._finish_early(guess, early, sends, verdict)
        return self._result(check)

    def _log_timing(self, slug: str, timing: dict[str, float], models: str, early: str) -> None:
        """How long each step of a check took, for the AI calls sensor."""
        rows = self.data.setdefault("timing", [])
        rows.append({**timing, "camera": slug, "by": models, **({"early": early} if early else {})})
        del rows[:-TIMINGS_KEPT]
        self._save()
        self._notify()

    def typical_timing(self) -> dict[str, Any]:
        """The middle time of each step over the checks kept, split by who named them."""
        rows = self.data.get("timing", [])
        out: dict[str, Any] = {}
        for who, mine in (
            ("local", [r for r in rows if str(r.get("by", "")).startswith("Local")]),
            ("ai", [r for r in rows if "ai" in r]),
        ):
            if mine:
                steps = {k: [r[k] for r in mine if k in r] for k in ("photo", "local", "ai", "total")}
                out[who] = {"checks": len(mine), **{k: round(median(v), 1) for k, v in steps.items() if v}}
        out["early_alerts"] = sum("early" in r for r in rows)
        per: dict[str, list[dict]] = {}
        for r in rows:
            if "photo" in r:
                per.setdefault(r.get("camera", ""), []).append(r)
        out["cameras"] = {  # which camera's picture is slow, and how it is taken
            slug: {"photo": round(median(r["photo"] for r in mine), 1), "from_stream": bool(mine[-1].get("stream"))}
            for slug, mine in per.items()
        }
        return out

    async def _name(
        self, cam: CameraConfig, detector: dict[str, Any] | None, *, free_only: bool = False
    ) -> tuple[logic.Verdict, str]:
        """What's in a frame, and who said so. The local model first when it has proved it
        gets the name right (no AI call); otherwise the AI, with the local model's name
        filling in when no AI answers. free_only (scans of old footage): no paid last
        resort and no wait to try again, so live checks keep their quota."""
        naming = self.options.get(CONF_LOCAL_NAMING, LOCAL_FIRST)
        label = f"Local model ({(detector or {}).get('model') or 'trained'})"
        # While any animal is missing the AI always looks: the local model may call the
        # missing one by a lookalike's name, and then nobody would be told.
        if naming == LOCAL_FIRST and not self.any_missing_mode():
            local = self._local_verdict(detector, sure_only=True)
            if local is not None:
                return local, label
            if kinds := self._only_others(detector):
                verdict = logic.Verdict(logic.NOTHING, logic.HIGH, "na", "", "", "", "")
                return verdict, f"{label}: {' and '.join(kinds)}, no animal"
        verdict, models = await self._identify_capped(cam, free_only=free_only)
        verdict = self._backed_up(verdict, detector)
        if verdict.animal == logic.NO_ANSWER and naming != LOCAL_OFF:
            fill = self._local_verdict(detector, sure_only=False)
            if fill is not None:
                return fill, f"{label}, no AI answered"
        return verdict, models

    def _backed_up(self, v: logic.Verdict, det: dict[str, Any] | None) -> logic.Verdict:
        """High means as good as certain, so an AI's own "high" about an animal isn't enough:
        the local model must name the same one, or both AI models must say it at high while
        the local model doesn't name another. Otherwise it is medium."""
        name = v.animal.lower()
        if v.confidence != logic.HIGH or v.animal in (logic.NOTHING, logic.NO_ANSWER) or name in logic.NOT_VISITORS:
            return v
        local = self._local_name(det)
        if local == name:
            return v
        looks = [logic.Answer.parse(said) for said in (v.first_look_said, v.second_opinion_said)]
        if local is None and all(a and a.name == name and a.confidence == logic.HIGH for a in looks):
            return v
        return replace(v, confidence=logic.MEDIUM)

    def _result(self, check: Check) -> dict[str, Any]:
        v = check.verdict
        return {
            "animal": v.animal,
            "confidence": v.confidence,
            "pattern": v.pattern,
            "description": v.description,
            "priority_candidate": v.priority_candidate,
            "first_look_said": v.first_look_said,
            "second_opinion_said": v.second_opinion_said,
            "models_used": check.models,
            "counted": check.counted,
        }

    async def _record(self, check: Check) -> list[Send]:
        """Track the sighting and plan its alerts (the caller sends them)."""
        cam, v, now = check.camera, check.verdict, check.at
        rules = self.rules
        counted = check.counted = logic.counts(v, rules) and not v.unchecked
        on_minutes = float(self.options.get(CONF_ON_CAMERA_MINUTES, 10))
        until = now + timedelta(minutes=on_minutes)

        cam_state = self.camera_state(cam.slug)
        cam_state["last"] = {
            "animal": v.animal,
            "confidence": v.confidence,
            "pattern": v.pattern,
            "description": v.description,
            "counted": counted,
            "priority_candidate": v.priority_candidate,
            "first_look_said": v.first_look_said,
            "second_opinion_said": v.second_opinion_said,
            "models_used": check.models,
            "time": _iso(now),
            "detector": check.detector,
        }
        if check.detector is not None and not check.models.startswith("Local"):
            self._score_detector(v, check.detector, now)
        if logic.is_noteworthy(v, rules):
            cam_state["last_noteworthy"] = v.animal
        if logic.is_visitor(v, rules, self.wildlife):
            cam_state["current"] = v.animal
            cam_state["current_until"] = _iso(until)

        seen = self._seen(check.detector, v)
        if seen:
            cam_state["last"]["seen"] = seen
        sid = uuid4().hex[:10]
        day = dt_util.as_local(now).date().isoformat()
        cam_state["last"]["id"] = sid
        # Checks of different cameras record in turn, so a slower one can record an older
        # time after a newer one: nothing newer is overwritten by it.
        if not (_dt((self.data.get("last_sighting") or {}).get("time")) or now) > now:
            self.data["last_sighting"] = {"camera": cam.name, **cam_state["last"]}
        wild = self.is_wildlife(v.animal)
        self._add_sighting(
            {
                "id": sid,
                "day": day,
                "time": _iso(now),
                "camera": cam.slug,
                "where": cam.name,
                "animal": v.animal,
                "confidence": v.confidence,
                "counted": counted,
                "log": logic.is_cat_for_log(v, rules)
                or (wild and v.animal.lower() not in logic.HARMLESS),
                "possible": wild and v.confidence == logic.LOW,
                **({"disagree": True} if self._detector_disagrees(check) else {}),
                **({"seen": seen} if seen else {}),
                # An unknown animal keeps what its coat looked like, so the card can draw it.
                **(
                    {"pattern": v.pattern, "base": v.base, "description": v.description}
                    if logic.is_unknown(v.animal)
                    else {}
                ),
            }
        )
        self._prune(now)
        if check.frame and self.options.get(CONF_DATASET, True):
            meta = {
                "id": sid,
                "time": _iso(now),
                "camera": cam.slug,
                "detector": check.detector,
                "ai_animal": v.animal,
                "ai_confidence": v.confidence,
                "first_look_said": v.first_look_said,
                "second_opinion_said": v.second_opinion_said,
                "models_used": check.models,
                "label": None,
                **({"named_by": "local"} if check.models.startswith("Local model") else {}),
                **({"ai_box": [round(c, 4) for c in v.box]} if v.box else {}),
            }
            await self._save_sample(day, sid, check.frame, meta)

        animal = self.animal_by_name(v.animal)
        newest = animal is not None and not (self.last_seen(animal) or now) > now
        if animal and counted and newest:
            state = self.animal_state(animal)
            state["last_seen"] = _iso(now)
            state["location"] = cam.name
            state["on_camera_until"] = _iso(until)
            state["on_camera_where"] = cam.name
            if check.frame:
                try:
                    async with self._photo_lock(animal):
                        await self.hass.async_add_executor_job(
                            _rotate_and_write, self.photo_path(animal), check.frame
                        )
                    state["photo_at"] = _iso(now)
                except OSError as err:
                    _LOGGER.warning("Photo for %s not saved: %s", animal.name, err)
            # The confirmed signal (a feeder's trigger) is HIGH only. Where comes first.
            if animal.priority and v.confidence == logic.HIGH:
                state["confirmed_where"] = cam.name
                state["last_confirmed"] = _iso(now)
                state["confirmed_until"] = _iso(until)

        self._save()
        self._notify()
        data = self.event_data(cam, v, check.models, now, counted=counted)
        data["sighting_id"] = sid
        self.hass.bus.async_fire(EVENT_SIGHTING, data)
        deterred = counted and v.animal.lower() in self.pests and await self._deter(cam)
        return self._plan_alerts(cam, v, now, sid, deterred=deterred)

    def event_data(
        self,
        cam: CameraConfig,
        v: logic.Verdict,
        models: str,
        now: datetime,
        test: bool = False,
        counted: bool | None = None,
    ) -> dict[str, Any]:
        if counted is None:
            counted = logic.counts(v, self.rules)
        return {
            "location": cam.slug,
            "location_name": cam.name,
            "camera": cam.camera,
            "animal": v.animal,
            "confidence": v.confidence,
            "pattern": v.pattern,
            "description": v.description,
            "priority_candidate": "yes" if v.priority_candidate else "no",
            "priority_animal": v.priority_candidate,
            "first_look_said": v.first_look_said,
            "second_opinion_said": v.second_opinion_said,
            "models_used": models,
            "counted": "yes" if counted else "no",
            "time": logic.clock(dt_util.as_local(now)),
            "image": self.image_url(cam.slug, now),
            "test": "yes" if test else "no",
            "source": DOMAIN,
        }
