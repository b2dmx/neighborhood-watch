"""Your answers: correcting a sighting, undoing it, and what follows."""
from __future__ import annotations

import logging
from bisect import bisect_left
from datetime import timedelta
import time
from typing import Any

from homeassistant.core import Event, callback
from homeassistant.util import dt as dt_util

from .. import dataset, logic
from ..const import ACTION_PREFIX, CONF_AI_NOTES, CONF_CAMERAS, CONF_TIPS, DOMAIN
from .files import _already_noted, _dt, _iso, _rotate_and_write, _row_time
from .models import AnimalConfig, CameraConfig

_LOGGER = logging.getLogger(__package__)


# What an answer changes on a sighting (and what undoing it puts back).
_ANSWER_KEYS = ("animal", "label", "user", "counted", "wrong", "confidence", "log", "empty_reason")


class ReviewMixin:
    """Your answers: correcting a sighting, undoing it, and what follows. Part of WatchEngine."""

    def _showing(self, row: dict[str, Any]) -> dict[str, Any]:
        """Where a camera (and the hub) still show this sighting, as it is now."""
        cam = self.camera_state(row.get("camera", "")) if row.get("camera") in self.cameras else {}
        found = {"last": cam.get("last"), "last_sighting": self.data.get("last_sighting")}
        shown = {k: dict(v) for k, v in found.items() if v and v.get("id") == row.get("id")}
        key = str(row.get("animal") or "").lower()
        if visit := (cam.get("visits") or {}).get(key):
            shown["visit"] = [key, visit]
        if "last" in shown:
            shown.update(current=cam.get("current"), noteworthy=cam.get("last_noteworthy"))
        return shown

    def _relabel_shown(self, row: dict[str, Any], before: str | None) -> None:
        """After an answer, the camera's last detection and the last sighting say what you
        said: nothing keeps showing what it was first taken for."""
        name = logic.NO_ANSWER if row.get("wrong") else row.get("animal")
        cam = self.camera_state(row.get("camera", "")) if row.get("camera") in self.cameras else {}
        for shown in (cam.get("last"), self.data.get("last_sighting")):
            if not shown or shown.get("id") != row.get("id"):
                continue
            if shown.get("animal") != name:
                shown.update(description="", pattern="", priority_candidate="",
                             first_look_said="", second_opinion_said="", detector=None)
                shown.pop("seen", None)
            shown.update(animal=name, confidence=row.get("confidence"), counted=bool(row.get("counted")))
        # The visit it opened for the first name goes too: that animal's real arrival alerts.
        key = str(before or "").lower()
        if key != str(name or "").lower() and (cam.get("visits") or {}).get(key) == row.get("time"):
            del cam["visits"][key]
        if (cam.get("last") or {}).get("id") != row.get("id"):
            return
        real = not row.get("wrong") and bool(
            self.animal_by_name(name or "") or logic.is_unknown(name or "") or self.is_wildlife(name or "")
        )
        if self.until_active(cam.get("current_until")):
            cam["current"] = name if real else None
        if cam.get("last_noteworthy") == before and before != name:
            cam["last_noteworthy"] = name if real else None

    def _show_again(self, row: dict[str, Any], shown: dict[str, Any]) -> None:
        """Undo: what the camera and the hub showed before the answer."""
        cam = self.camera_state(row.get("camera", "")) if row.get("camera") in self.cameras else {}
        if "last" in shown and (cam.get("last") or {}).get("id") == row.get("id"):
            cam["last"] = shown["last"]
            cam["current"], cam["last_noteworthy"] = shown.get("current"), shown.get("noteworthy")
        if cam and (visit := shown.get("visit")):
            cam.setdefault("visits", {}).setdefault(visit[0], visit[1])
        if "last_sighting" in shown and (self.data.get("last_sighting") or {}).get("id") == row.get("id"):
            self.data["last_sighting"] = shown["last_sighting"]

    async def async_mark_wrong(self, animal: AnimalConfig, camera: CameraConfig | None) -> dict[str, Any]:
        """Undo the latest counted sighting of `animal` (optionally at one camera)."""
        candidates = [
            s
            for s in self.counted_sightings(animal)
            if camera is None or s.get("camera") == camera.slug
        ]
        if not candidates:
            return {"removed": None}
        row = candidates[-1]
        await self.async_correct(row["id"], None, "wrong")
        return {"removed": {k: row[k] for k in ("time", "where", "animal", "confidence")}}

    def review_queue(self, days: int = 7) -> list[dict[str, Any]]:
        """Sightings nobody has answered yet, newest first: anything with an animal in it
        whose photo was kept. A confident "nothing" is left out, unless the local detector
        saw an animal in it (one of the two is wrong, and either answer teaches the detector)."""
        rows = self.sightings()
        cutoff = _iso(dt_util.utcnow() - timedelta(days=days)) or ""
        recent = rows[bisect_left(rows, cutoff, key=_row_time):]  # rows are time-ordered
        return [
            s
            for s in reversed(recent)
            if s.get("user") in (None, "other")  # "other" still waits for what it was
            and s.get("day")
            and (s.get("disagree") or not (s.get("animal") == logic.NOTHING and s.get("confidence") == logic.HIGH))
        ]

    def find_sighting(self, sid: str | None, camera: CameraConfig | None) -> dict[str, Any] | None:
        rows = self.sightings()
        if sid:
            return next((s for s in reversed(rows) if s.get("id") == sid), None)
        for s in reversed(rows):
            if camera is None or s.get("camera") == camera.slug:
                return s
        return None

    async def async_correct(
        self, sid: str | None, camera: CameraConfig | None, answer: str
    ) -> dict[str, Any]:
        """A person's verdict on a sighting (see _correct), recorded one at a time with the
        checks, so an answer and a check never rewrite the same photo at once."""
        async with self._lock:
            return await self._correct(sid, camera, answer)

    async def async_undo_last(self) -> dict[str, Any]:
        """Take back the last answer (see _undo_last)."""
        async with self._lock:
            return await self._undo_last()

    async def async_mark(
        self, sid: str, box: list[float] | None, *, skip: bool = False, day: str | None = None
    ) -> dict[str, Any]:
        """Where the animal is in a saved photo, marked by a person (0-1: x1, y1, x2, y2;
        None takes the mark away). The detector's training uses it before any other box, and
        the zoomed-in photo is cut around it. skip (with no box): it can't be boxed. day: the
        photo's folder, for one no sighting remembers any more."""
        row = self.find_sighting(sid, None)
        day = (row or {}).get("day") or day or self.photo_day(sid)
        if not day:
            return {"marked": None}
        if box is not None:
            x1, y1, x2, y2 = (min(1.0, max(0.0, float(v))) for v in box)
            box = [min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)]
            if box[2] - box[0] < 0.005 or box[3] - box[1] < 0.005:
                return {"marked": None}
        async with self._lock:  # one rewrite of the photo's record at a time (an answer may follow at once)
            saved = await self.hass.async_add_executor_job(
                dataset.set_box, self.dataset_root, day, sid, box, skip
            )
        if not saved:
            return {"marked": None}
        if box is not None or skip:  # it no longer waits for a box
            waiting = [i for i in self.need_box if i["id"] != sid]
            self.need_box_total -= len(self.need_box) - len(waiting)
            self.need_box = waiting
            self._boxes_done.add(sid)
        else:
            self._boxes_done.discard(sid)
        if row is not None and not skip:
            row["box"] = bool(box)
            row["box_at"] = int(time.time() * 1000)  # a new picture address: browsers keep the old one
            self._save()
        self._notify()
        return {"marked": sid, "box": box}

    async def _correct(
        self, sid: str | None, camera: CameraConfig | None, answer: str
    ) -> dict[str, Any]:
        """A person's verdict on a sighting: "right", "wrong", or what it really was.

        Tracking moves to the right animal, the photo follows, and the training sample is
        labelled. The AI itself does not learn from this; the labelled frames are for a
        custom model.
        """
        row = self.find_sighting(sid, camera)
        if row is None:
            return {"corrected": None}
        answer = answer.strip()
        if row.get("animal") == logic.NO_ANSWER and answer.lower() in ("right", "wrong"):
            answer = "other"
        # Remember how it was, so the last answer can be undone.
        undo = {"id": row.get("id"), "at": _iso(dt_util.utcnow()), "answer": answer,
                "before": {k: row.get(k) for k in _ANSWER_KEYS}, "shown": self._showing(row)}
        before = row.get("animal")
        old = self.animal_by_name(before or "")
        if row.get("scan") or (row.get("user") == "other" and answer.lower() != "other"):
            # Scanned footage can be old: a verdict labels it, never moves tracking. A sighting
            # already marked "something else" was taken off its animal then.
            old = None
        if answer.lower() in ("unsure", "not sure", "skip", "maybe"):
            # Looked at, but no verdict: leaves the queue, never labels the training frame.
            row["user"] = "unsure"
            row["label"] = None
            if old:  # you looked and couldn't back it: it no longer counts as confirmed
                self._reconfirm(old, row, lost=True)
        elif answer.lower() == "right":
            # Also after an earlier "wrong": it's back on the animal. A person's yes is as
            # sure as it gets (a priority animal's confirmed sighting).
            row.update(label=before, user="right", wrong=False, confidence="confirmed")
            if old:
                row["counted"] = True
                row["log"] = True
                await self._recompute(old, row)
        elif answer.lower() in ("other", "wrong"):
            # Not that animal ("other": to be picked later, so it stays in To review): off the
            # animal's tracking.
            row["label"] = f"not:{before}"
            row["user"] = answer.lower()
            row["wrong"] = True
            if old:
                await self._recompute(old, row, removed=True)
        else:
            new = self.animal_by_name(answer)
            name, reason = self._canon(answer)
            row.update(animal=name, label=name, user="corrected", counted=True, wrong=False)
            row["confidence"] = "confirmed"
            if reason:
                row["empty_reason"] = reason
            else:
                row.pop("empty_reason", None)
            row["log"] = bool(
                new
                or logic.is_unknown(name)
                or (self.is_wildlife(name) and name.lower() not in logic.HARMLESS)
            )
            if old and old is not new:
                await self._recompute(old, row, removed=True)
            if new and not row.get("scan"):
                await self._recompute(new, row)
        if row.get("day"):
            await self.hass.async_add_executor_job(
                dataset.set_label, self.dataset_root, row["day"], row["id"], row["label"], row["user"],
                row.get("empty_reason"),
            )
        undo["after"] = row.get("animal")
        undo["where"] = row.get("where")
        if row.get("user") != "unsure":
            self._relabel_shown(row, before)
        self._refresh_summary()
        self.data["last_answer"] = undo
        self._save()
        self._notify()
        return {"corrected": {k: row.get(k) for k in ("id", "time", "where", "animal", "label")}, "was": before}

    async def _undo_last(self) -> dict[str, Any]:
        """Take back the last answer: the sighting is as it was (back in To review), and
        tracking and the photo follow."""
        undo = self.data.pop("last_answer", None)
        row = self.find_sighting(undo.get("id"), None) if undo else None
        if row is None:
            self._notify()
            return {"undone": None}
        names = {row.get("animal"), undo["before"].get("animal")}
        for k, v in undo["before"].items():
            if v is None:
                row.pop(k, None)
            else:
                row[k] = v
        for name in names:
            subject = self.animal_by_name(name or "")
            if subject and not row.get("scan"):
                here = row.get("animal") == subject.name and row.get("counted") and not row.get("wrong")
                await self._recompute(subject, row, removed=not here)
        self._show_again(row, undo.get("shown") or {})
        self._refresh_summary()
        if row.get("day"):
            await self.hass.async_add_executor_job(
                dataset.set_label, self.dataset_root, row["day"], row["id"], row.get("label"), row.get("user"),
                row.get("empty_reason"),
            )
        self._save()
        self._notify()
        return {"undone": row.get("id"), "answer": undo.get("answer")}

    def _reconfirm(
        self, subject: AnimalConfig, row: dict[str, Any], *, lost: bool, removed: bool = False
    ) -> None:
        """A priority animal's confirmed signal after a sighting changed. lost: this one no
        longer backs it (it was another animal, or you aren't sure)."""
        state = self.animal_state(subject)
        sure = [
            s for s in self.counted_sightings(subject)
            if s.get("confidence") in (logic.HIGH, "confirmed") and s.get("user") != "unsure"
        ]
        if subject.priority:
            if sure:
                state["last_confirmed"] = sure[-1]["time"]
                state["confirmed_where"] = sure[-1]["where"]
            elif removed or state.get("last_confirmed") == row.get("time"):
                state["last_confirmed"] = None
                state["confirmed_where"] = None
        if lost and (not sure or sure[-1]["time"] < row.get("time", "")):
            state["confirmed_until"] = None

    async def _recompute(
        self, subject: AnimalConfig, row: dict[str, Any], removed: bool = False
    ) -> None:
        """Rebuild last seen / location / photo after a sighting was removed or added."""
        state = self.animal_state(subject)
        rows = self.counted_sightings(subject)
        latest = rows[-1] if rows else None
        state["last_seen"] = latest["time"] if latest else None
        state["location"] = latest["where"] if latest else None
        known = subject.known_last_seen
        if known and (latest is None or known > (_dt(latest["time"]) or known)):
            state["last_seen"] = _iso(known)
            state["location"] = subject.known_location
        self._reconfirm(subject, row, lost=removed or row.get("user") == "unsure", removed=removed)
        if removed and (latest is None or latest["time"] < row.get("time", "")):
            state["on_camera_until"] = None
        photo = self.photo_path(subject)
        if removed:
            if state.get("photo_at") == row.get("time"):
                state["on_camera_until"] = None
                state["confirmed_until"] = None
                # Its photo came from the sighting taken away: back to its last real photo.
                await self._real_photo(subject)
            cam_state = self.camera_state(row.get("camera", ""))
            if cam_state.get("current") == subject.name:
                cam_state["current"] = None
        elif latest is row and row.get("day") and state.get("photo_at") != row.get("time"):
            frame = await self.hass.async_add_executor_job(
                dataset.read_frame, self.dataset_root, row["day"], row["id"]
            )
            if frame:
                try:
                    async with self._photo_lock(subject):
                        await self.hass.async_add_executor_job(_rotate_and_write, photo, frame)
                    state["photo_at"] = row["time"]
                except OSError as err:
                    _LOGGER.warning("%s: the photo wasn't updated: %s", subject.name, err)

    @callback
    def _on_phone_action(self, event: Event) -> None:
        """Right / Not sure / Other (what was typed, if anything) buttons on an alert."""
        parts = str(event.data.get("action", "")).split("|")
        if len(parts) < 3 or parts[0] != ACTION_PREFIX:
            return
        verb, sid = parts[1], parts[2]
        typed = str(event.data.get("reply_text") or "").strip()
        if verb == "other" and typed:
            verb = "was"
        if verb == "was":  # also the "It was…" button on older alerts
            if not typed:
                return
            target = self.animal_by_name(typed)
            wild = next((w for w in self.wildlife if w.lower() == typed.lower()), None)
            answer = target.name if target else wild or typed
        elif verb in ("right", "wrong", "unsure", "other"):
            answer = verb
        else:
            return
        self.entry.async_create_task(self.hass, self.async_correct(sid, None, answer), f"{DOMAIN} correct {sid}")

    def add_note(self, note: str, camera: CameraConfig | None = None, animal: str | None = None) -> str:
        """Add a note for the AI where it belongs: a camera's view notes or an animal's
        identification tips. Returns where it went.

        The note takes effect at once and is saved in the settings without a reload (a
        reload turns the deterrent lights off and cuts a running check short).
        """
        note = note.strip()
        if camera is not None:
            cameras = dict(self.entry.options.get(CONF_CAMERAS) or {})
            data = dict(cameras[camera.subentry_id])
            if _already_noted(note, data.get(CONF_AI_NOTES)):
                return camera.name
            data[CONF_AI_NOTES] = f"{(data.get(CONF_AI_NOTES) or '').strip()} {note}".strip()
            cameras[camera.subentry_id] = data
            camera.ai_notes = data[CONF_AI_NOTES]
            self.options[CONF_CAMERAS] = cameras
            # Counted first: the update listener can run before the update call returns.
            self.own_updates += 1
            if not self.hass.config_entries.async_update_entry(
                self.entry, options={**self.entry.options, CONF_CAMERAS: cameras}
            ):
                self.own_updates -= 1
            self._notify()
            return camera.name
        subject = self.animal_by_name(animal or "")
        if subject is None:
            raise ValueError(f"unknown animal {animal}")
        subentry = self.entry.subentries[subject.subentry_id]
        old = (subentry.data.get(CONF_TIPS) or "").strip()
        if _already_noted(note, old):
            return subject.name
        subject.tips = f"{old} {note}".strip()
        self.own_updates += 1
        if not self.hass.config_entries.async_update_subentry(
            self.entry, subentry, data={**subentry.data, CONF_TIPS: subject.tips}
        ):
            self.own_updates -= 1
        self._notify()
        return subject.name
