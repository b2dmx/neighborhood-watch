"""Says when a helper on your own machine (the local detector, the NAS AI) stops answering,
and when it is back. Checks carry on without them, so nothing else would show it."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from functools import lru_cache
from io import BytesIO
import logging
from typing import Any

from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .. import logic
from ..const import AI_TIMEOUT, CONF_FIRST_LOOK, CONF_SECOND_OPINION, DOMAIN
from .files import _dt, _iso
from .models import RecipientConfig

_LOGGER = logging.getLogger(__package__)

DETECTOR, NAS_AI = "detector", "nas_ai"
NAMES = {DETECTOR: "The local detector", NAS_AI: "The NAS AI"}
PROBE_TICK = timedelta(minutes=5)  # how often one that failed is asked again
PROBE_EVERY = timedelta(minutes=15)  # how often one that answers is asked, in watch hours
DOWN_AFTER = timedelta(minutes=4)  # failing for this long, not just two cameras at one moment


@lru_cache(maxsize=1)
def _blank() -> bytes:
    from PIL import Image  # noqa: PLC0415

    out = BytesIO()
    Image.new("RGB", (320, 240), "gray").save(out, "JPEG")
    return out.getvalue()


class OutageMixin:
    """Watches the detector and the NAS AI. Part of WatchEngine."""

    def _nas_ai(self) -> str | None:
        """The NAS AI's entity, when it is one of the models in use."""
        entity = er.async_get(self.hass).async_get_entity_id("ai_task", DOMAIN, f"{self.entry.entry_id}_hub_nas_ai")
        used = [*(self.options.get(CONF_FIRST_LOOK) or []), *(self.options.get(CONF_SECOND_OPINION) or [])]
        return entity if entity in used else None

    def _helpers_in_use(self) -> list[str]:
        if not self._detector_url():
            return []
        return [DETECTOR, *([NAS_AI] if self._nas_ai() else [])]

    def _start_outage_watch(self) -> None:
        """At start: forget the ones no longer used, and show again what is still down."""
        stored = self.data.setdefault("helpers", {})
        used = self._helpers_in_use()
        for key in NAMES:
            if key not in used:
                stored.pop(key, None)
            self._outage_issue(key)

    @callback
    def _on_probe(self, now: datetime) -> None:
        if not self._probing and self._helpers_in_use():
            self.entry.async_create_background_task(self.hass, self._probe(now), f"{DOMAIN} helpers answering")

    async def _probe(self, now: datetime) -> None:
        """Ask each one a real question (a blank picture; one word). Being reachable isn't
        enough: a stuck one still says it is fine."""
        self._probing = True
        try:
            for key in self._helpers_in_use():
                state = self.data.setdefault("helpers", {}).get(key) or {}
                asked = self._probed.get(key)
                if not state.get("failing_since") and (
                    not self.is_night() or (asked is not None and now - asked < PROBE_EVERY)
                ):
                    continue
                self._probed[key] = now
                if key == DETECTOR:
                    await self._detect(await self.hass.async_add_executor_job(_blank))  # it reports the result
                else:
                    await self._probe_nas_ai()
        finally:
            self._probing = False

    async def _probe_nas_ai(self) -> None:
        model = self._nas_ai()
        try:
            async with asyncio.timeout(AI_TIMEOUT):
                async with async_get_clientsession(self.hass).post(
                    f"{self._detector_url()}/ask", json={"prompt": "Reply with only the word: ready", "images": []}
                ) as response:
                    body = await response.json(content_type=None)
            if response.status != 200 or not str(body.get("text") or "").strip():
                raise ValueError(str(body.get("error") or response.status))
        except Exception as err:  # noqa: BLE001 - any failure is no answer
            self._helper_result(NAS_AI, str(err)[:200] or type(err).__name__)
            return
        # Answering again: back in use now, not when its rest is over.
        self._resting.pop(model, None)
        self._rest_fails.pop(model, None)
        self._helper_result(NAS_AI, None)

    @callback
    def _helper_result(self, key: str, error: str | None) -> None:
        """A helper answered (error None) or didn't, in a check or when asked here."""
        helpers = self.data.setdefault("helpers", {})
        now = dt_util.utcnow()
        state = helpers.get(key)
        if error is None:
            if state is None:
                return
            del helpers[key]
            self._save()
            if state.get("down"):
                self._outage_issue(key)
                self._tell_outage(key, "is answering again", "Neighborhood Watch is using it again.")
            return
        if state is None:
            state = helpers[key] = {"failing_since": _iso(now)}
        state["error"] = error
        since = _dt(state["failing_since"]) or now
        if not state.get("down") and now - since >= DOWN_AFTER:
            state["down"] = True
            _LOGGER.warning("%s has stopped answering: %s", NAMES[key], error)
            self._outage_issue(key)
            self._tell_outage(
                key, "has stopped answering",
                f"No answer since {self._outage_time(since)}. Until it's back, photos go to your other AI models.",
            )
        self._save()

    @staticmethod
    def _outage_time(at: datetime) -> str:
        return dt_util.as_local(at).strftime("%I:%M %p").lstrip("0")

    def _outage_issue(self, key: str) -> None:
        """The Repairs notice: there while it is down, gone when it is back."""
        state: dict[str, Any] = self.data.setdefault("helpers", {}).get(key) or {}
        if not state.get("down"):
            ir.async_delete_issue(self.hass, DOMAIN, f"{key}_silent")
            return
        since = dt_util.as_local(_dt(state["failing_since"]) or dt_util.utcnow())
        ir.async_create_issue(
            self.hass, DOMAIN, f"{key}_silent", is_fixable=False, severity=ir.IssueSeverity.WARNING,
            translation_key=f"{key}_silent",
            translation_placeholders={
                "since": f"{since:%b} {since.day}, {self._outage_time(since)}", "error": str(state.get("error") or ""),
            },
        )

    def _tell_outage(self, key: str, what: str, message: str) -> None:
        """A normal notification (never critical) to the administrators; "back" replaces "stopped"."""
        alert = logic.Alert(
            kind="outage", title=f"{NAMES[key]} {what}", message=message, tag=f"nw_{key}_silent", urgency=logic.NORMAL,
        )

        async def tell() -> None:
            for person in await self._administrators():
                await self._send(person, alert, "", [])

        self.entry.async_create_background_task(self.hass, tell(), f"{DOMAIN} outage notice")

    async def _administrators(self) -> list[RecipientConfig]:
        """The people whose Home Assistant user is an administrator; everyone if none is known."""
        found = []
        for person in self.recipients:
            state = self.hass.states.get(person.person) if person.person else None
            user_id = state.attributes.get("user_id") if state else None
            user = await self.hass.auth.async_get_user(user_id) if user_id else None
            if user is not None and user.is_admin:
                found.append(person)
        return found or list(self.recipients)
