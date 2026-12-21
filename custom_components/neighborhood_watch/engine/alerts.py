"""Who hears about a sighting, and scaring pests off."""
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime
from typing import Any

from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .. import logic
from ..const import (
    CONF_EARLY_ALERT,
    CONF_LOCAL_NAMING,
    EARLY_MIN_ACCURACY,
    EARLY_OFF,
    EARLY_USUAL,
    LOCAL_FIRST,
    LOCAL_OFF,
    ACTION_PREFIX,
    CONF_ALERTS,
    CONF_BUTTONS,
    CONF_REVIEW_PAGE,
    QUIET_NONE,
    VISIT_SLACK_MINUTES,
    DOMAIN,
    EVENT_SIGHTING,
)
from .files import _dt, _iso
from .models import CameraConfig, RecipientConfig, Send

_LOGGER = logging.getLogger(__package__)


class AlertsMixin:
    """Who hears about a sighting, and scaring pests off. Part of WatchEngine."""

    def _repeat(self, cam: CameraConfig, v: logic.Verdict, now: datetime) -> tuple[bool, str | None]:
        """Is this the same visit as the subject's last sighting at this camera?"""
        subject = logic.subject_of(v, self.named, self.pests)
        if subject is None:
            return False, None
        visits = self.camera_state(cam.slug).setdefault("visits", {})
        gap = logic.cooldown_window(cam.cooldown, subject.priority, False).total_seconds() / 60
        same = logic.same_visit(_dt(visits.get(subject.key)), now, gap, VISIT_SLACK_MINUTES)
        return same, subject.key

    def _alerts_for(
        self,
        person: RecipientConfig,
        cam: CameraConfig,
        v: logic.Verdict,
        when: str,
        missing: set[str],
        **how: Any,
    ) -> list[logic.Alert]:
        """What this person hears about a sighting: the alerts they get, their mutes and
        whether missing-mode alerts go to them."""
        alerts = logic.plan_alerts(
            v, logic.CameraRule(cam.slug, cam.name), self.named, self.specs_for(person), missing, when,
            pests=self.pests, **how,
        )
        kept = []
        for alert in alerts:
            if alert.audience == logic.AUDIENCE_MISSING and not person.missing_alerts:
                continue
            if alert.audience == logic.AUDIENCE_NOT_MISSING and person.missing_alerts:
                continue
            if alert.kind != "missing" and {alert.subject.lower(), v.animal.lower()} & person.muted:
                continue
            kept.append(alert)
        return kept

    def _plan_alerts(
        self,
        cam: CameraConfig,
        v: logic.Verdict,
        now: datetime,
        sid: str | None,
        test: bool = False,
        deterred: bool = False,
    ) -> list[Send]:
        """Who gets which alert; _deliver sends them."""
        if not self.options.get(CONF_ALERTS, True) or not self.recipients:
            return []
        missing = {a.key for a in self.animals.values() if self.missing_mode(a)}
        repeat, visit_key = (False, None) if test else self._repeat(cam, v, now)
        when = logic.clock(dt_util.as_local(now))
        planned = [
            (person, alert)
            for person in self.recipients
            for alert in self._alerts_for(person, cam, v, when, missing, test=test, repeat=repeat, deterred=deterred)
        ]
        if visit_key and any(a.kind != "missing" for _p, a in planned):
            self.camera_state(cam.slug).setdefault("visits", {})[visit_key] = _iso(now)
            self._save()
        if not planned:
            return []
        image = self.image_url(cam.slug, now)
        actions = []
        if sid and self.options.get(CONF_BUTTONS, True):
            actions = [
                {"action": f"{ACTION_PREFIX}|right|{sid}", "title": "✓ Right"},
                {"action": f"{ACTION_PREFIX}|unsure|{sid}", "title": "? Not sure"},
                # "Other": it was something else. It opens a box to type (or say) what it was;
                # sent empty, the sighting leaves that animal's tracking and waits in To review.
                {
                    "action": f"{ACTION_PREFIX}|other|{sid}",
                    "title": "… Other",
                    "behavior": "textInput",
                    "textInputButtonTitle": "Save",
                    "textInputPlaceholder": "What was it? e.g. Raccoon",
                },
            ]
        # In order: every missing-mode alert first.
        planned.sort(key=lambda pa: pa[1].kind != "missing")
        return [(person, alert, image, actions) for person, alert in planned]

    def _early_sends(
        self, cam: CameraConfig, detector: dict[str, Any] | None, now: datetime
    ) -> tuple[str, list[Send]]:
        """"Likely <name>" from the local model while the AI looks: (the name, who hears it).
        Never critical, only to phones whose notification can be replaced or cleared, and
        nothing about it is recorded: the answer that follows decides."""
        mode = self.options.get(CONF_EARLY_ALERT, EARLY_USUAL)
        naming = self.options.get(CONF_LOCAL_NAMING, LOCAL_FIRST)
        if mode == EARLY_OFF or naming == LOCAL_OFF or not self.options.get(CONF_ALERTS, True):
            return "", []
        if naming == LOCAL_FIRST and not self.any_missing_mode() and self._local_verdict(detector, sure_only=True):
            return "", []  # the AI isn't asked: the real alert is just as quick
        guess = self._local_verdict(detector, sure_only=False)
        if guess is None:
            return "", []
        if mode == EARLY_USUAL and (
            guess.confidence == logic.LOW  # a weak score, or a speck of an animal
            or float(detector.get("accuracy") or 0.0) < EARLY_MIN_ACCURACY
            and not self._trusts(detector)
        ):
            return "", []
        guess = replace(guess, confidence=logic.HIGH, unchecked=False)  # weighed like a real one
        if self._repeat(cam, guess, now)[0]:
            return "", []
        missing = {a.key for a in self.animals.values() if self.missing_mode(a)}
        when = logic.clock(dt_util.as_local(now))
        image = self.image_url(cam.slug, now)
        sends: list[Send] = []
        for person in self.recipients:
            if not person.notify.startswith("mobile_app_"):
                continue
            early = {
                a.tag: replace(
                    a, title=f"Likely {guess.animal} — {cam.name}", message=f"{when} · Checking…",
                    urgency=logic.NORMAL, volume=None, quiet=False,
                )
                for a in self._alerts_for(person, cam, guess, when, missing)
            }
            sends += [(person, alert, image, []) for alert in early.values()]
        return guess.animal, sends

    async def _finish_early(self, guess: str, early: list[Send], sends: list[Send], v: logic.Verdict) -> None:
        """Deliver the real alerts. One that confirms the guess replaces it without a second
        sound; a guess nothing replaces is taken off the phone."""
        told = {(person.switch_key, alert.tag) for person, alert, _i, _a in early}
        final = [
            (person, replace(alert, quiet=True), image, actions)
            if (person.switch_key, alert.tag) in told and v.animal == guess and alert.urgency != logic.CRITICAL
            else (person, alert, image, actions)
            for person, alert, image, actions in sends
        ]
        replaced = {(person.switch_key, alert.tag) for person, alert, _i, _a in final}
        for person, alert, _image, _actions in early:
            if (person.switch_key, alert.tag) not in replaced:
                await self._clear(person, alert.tag)
        await self._deliver(final)

    async def _clear(self, person: RecipientConfig, tag: str) -> None:
        try:
            await self.hass.services.async_call(
                "notify", person.notify, {"message": "clear_notification", "data": {"tag": tag}}, blocking=True
            )
        except Exception as err:  # noqa: BLE001 - one phone failing must not stop the others
            _LOGGER.warning("Clearing an alert for %s failed: %s", person.name, err)

    async def _deliver(self, sends: list[Send]) -> None:
        """In order (a missing-mode alert first); one phone failing never stops the others."""
        for send in sends:
            await self._send(*send)

    def _quiet(self, person: RecipientConfig) -> bool:
        """In one of the person's quiet zones (work) or inside their quiet hours."""
        now = dt_util.now()
        for first, last, days in person.quiet_times:
            start, end = dt_util.parse_time(first), dt_util.parse_time(last)
            if start and end and start != end and logic.in_schedule(now, start, end, days):
                return True
        if not person.person or not person.quiet_zones:
            return False
        state = self.hass.states.get(person.person)
        if state is None:
            return False
        for zone_id in person.quiet_zones:
            zone = self.hass.states.get(zone_id)
            names = {zone_id.split(".", 1)[-1]}
            if zone is not None:
                names.add(zone.name)
            if state.state in names:
                return True
        return False

    async def _send(
        self, person: RecipientConfig, alert: logic.Alert, image: str, actions: list[dict[str, str]]
    ) -> None:
        quiet = self._quiet(person)
        if quiet and person.quiet_mode == QUIET_NONE and alert.kind != "missing":
            return  # missing-mode alerts always arrive, at most as normal ones
        # A repeat in the same visit replaces the earlier notification without a sound;
        # a person whose "gets critical alerts" switch is off gets a normal one.
        critical = (
            alert.urgency == logic.CRITICAL
            and not quiet
            and not alert.quiet
            and self.person_critical_on(person)
        )
        payload: dict[str, Any] = {"title": alert.title, "message": alert.message}
        if person.notify.startswith("mobile_app_"):
            # One payload for both Companion apps: iOS reads "push", Android reads
            # ttl / priority / channel; each ignores the other's keys.
            level = "critical" if critical else "passive" if alert.quiet else "active"
            push: dict[str, Any] = {"interruption-level": level}
            data: dict[str, Any] = {"tag": alert.tag, "push": push}
            if image:
                data["image"] = image
            if alert.quiet:
                data["alert_once"] = True  # Android: update in place, silently
            if critical:
                push["sound"] = {
                    "name": person.sound,
                    "critical": 1,
                    "volume": alert.volume if alert.volume is not None else person.volume,
                }
                data.update({"ttl": 0, "priority": "high", "channel": "alarm_stream"})
            if actions:
                data["actions"] = actions
            if page := self.options.get(CONF_REVIEW_PAGE):
                data["url"] = data["clickAction"] = page  # tapping the alert opens the review
            payload["data"] = data
        elif image:
            # Other services have no attachment: the picture's link goes in the text.
            payload["message"] = f"{alert.message}\n{image}"
        try:
            await self.hass.services.async_call("notify", person.notify, payload, blocking=True)
        except Exception as err:  # noqa: BLE001 - one phone failing must not stop the others
            _LOGGER.warning("Alert to %s failed: %s", person.name, err)

    async def _deter(self, cam: CameraConfig) -> bool:
        """Lights on (and a sound) at this camera to scare a pest off. True when its
        lights are on for it."""
        if not cam.deter_lights and not cam.deter_sound:
            return False
        lit = bool(cam.deter_lights)
        if cancel := self._deterring.pop(cam.slug, None):
            cancel()  # already running: restart the timer, keep what we turned on
            turned_on = self.data.setdefault("deterring", {}).get(cam.slug, [])
        else:
            turned_on = [
                e for e in cam.deter_lights if (s := self.hass.states.get(e)) and s.state == "off"
            ]
            self.data.setdefault("deterring", {})[cam.slug] = turned_on
            self._save()
            if cam.deter_lights:
                try:
                    await self.hass.services.async_call(
                        "homeassistant", "turn_on", {"entity_id": cam.deter_lights}, blocking=False
                    )
                except Exception as err:  # noqa: BLE001 - a deterrent never stops the alerts
                    _LOGGER.warning("%s: deterrent lights failed: %s", cam.name, err)
                    lit = False
        if cam.deter_sound and cam.deter_sound.get("entity_id"):
            try:
                await self.hass.services.async_call(
                    "media_player",
                    "play_media",
                    {
                        "entity_id": cam.deter_sound["entity_id"],
                        "media_content_id": cam.deter_sound.get("media_content_id"),
                        "media_content_type": cam.deter_sound.get("media_content_type", "music"),
                    },
                    blocking=False,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("%s: deterrent sound failed: %s", cam.name, err)

        async def lights_back(_now: datetime) -> None:
            self._deterring.pop(cam.slug, None)
            back = self.data.setdefault("deterring", {}).pop(cam.slug, [])
            self._save()
            await self._lights_off(back)

        self._deterring[cam.slug] = async_call_later(
            self.hass, cam.deter_minutes * 60, lights_back
        )
        return lit

    async def _scan_done_alert(self, record: dict[str, Any]) -> None:
        if not self.options.get(CONF_ALERTS, True) or not self.recipients:
            return
        tally = record.get("tally") or {}
        found = ", ".join(f"{n} {k}" for k, n in sorted(tally.items(), key=lambda kv: -kv[1])) or "no animals"
        alert = logic.Alert(
            "scan",
            f"Scan finished — {record['folder']}",
            f"{record.get('files_total') or 0} files: {found}."
            + (f"\nReport: {record['report']}" if record.get("report") else ""),
            f"scan_{record['id']}",
            logic.NORMAL,
        )
        await self._deliver([(person, alert, "", []) for person in self.recipients])

    async def async_test_alert(self, alert_id: str, person_id: str) -> dict[str, Any]:
        """Send one alert to one person as it would arrive right now: ringing or not, and
        held back by their quiet places and hours. Says what happened."""
        alert = next((a for a in self.alert_list if a["id"] == alert_id), None)
        person = next((r for r in self.recipients if r.subentry_id == person_id), None)
        if alert is None or person is None:
            raise ValueError("That alert or person isn't there any more.")
        where = alert.get("where") or []
        cam = next((c for c in self.cameras.values() if logic.EVERY in where or c.slug in where), None)
        place = cam.name if cam else "your cameras"
        quiet = self._quiet(person)
        if quiet and person.quiet_mode == QUIET_NONE:
            return {"sent": False, "why": "quiet"}
        rings = bool(alert.get("ring")) and not quiet and self.person_critical_on(person)
        when = logic.clock(dt_util.now())
        test = logic.Alert(
            "animal",
            f"TEST · {self.alert_label(alert)} — {place}",
            f"{when} · {logic.BARS[alert.get('sure', logic.MEDIUM)]}",
            f"test_{alert_id}",
            logic.CRITICAL if alert.get("ring") else logic.NORMAL,
        )
        await self._send(person, test, "", [])
        why = "" if rings or not alert.get("ring") else ("quiet" if quiet else "person")
        return {"sent": True, "rings": rings, "why": why}

    def test_event(self, cam: CameraConfig, animal: str, confidence: str, candidate: str) -> dict[str, Any]:
        now = dt_util.utcnow()
        rule = self.named.get(animal.lower())
        if candidate == "auto":
            candidate_name = rule.name if rule and rule.priority else ""
        elif candidate == "yes":
            candidate_name = next((a.name for a in self.animals.values() if a.priority), animal)
        else:
            candidate_name = ""
        verdict = logic.Verdict(
            rule.name if rule else animal,
            confidence,
            "na",
            "test description" if logic.is_unknown(animal) else "",
            candidate_name,
            "",
            "",
        )
        data = self.event_data(cam, verdict, "test", now, test=True)
        self.hass.bus.async_fire(EVENT_SIGHTING, data)
        self.entry.async_create_task(
            self.hass, self._deliver(self._plan_alerts(cam, verdict, now, None, test=True)), f"{DOMAIN} test alert"
        )
        return data
