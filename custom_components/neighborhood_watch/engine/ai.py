"""Asking the AI models: which one, in what order, and what they said."""
from __future__ import annotations

import logging
import asyncio
from dataclasses import replace
from datetime import timedelta
from statistics import median
import time
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.util import dt as dt_util

from .. import logic
from ..const import (
    CONF_HEDGE_SECONDS,
    DOMAIN,
    AI_TIMEOUT,
    COMMON_WILDLIFE,
    CONF_EXTRA_RULES,
    CONF_FIRST_LOOK,
    CONF_INSTRUCTIONS,
    CONF_MAIN_END,
    CONF_MAIN_START,
    CONF_PAID,
    CONF_REFERENCE_PHOTOS,
    CONF_SECOND_OPINION,
    QUOTA_TZ,
    TASK_NAME,
)
from .files import _iso
from .models import CameraConfig

_LOGGER = logging.getLogger(__package__)

BUSY_RETRY_SECONDS = 3
NO_ANSWER_RETRY_SECONDS = 45  # every model failed: one more try after this, if time allows
IDENTIFY_CAP_SECONDS = 150  # all AI calls of one check together

# A model that was overloaded or timed out sits out this long: under heavy demand every
# call to it would fail slowly, so the next model in the chain is asked straight away.
MODEL_REST = timedelta(minutes=10)
# Each time in a row it fails that way again, it sits out twice as long, up to this.
MODEL_REST_MAX = timedelta(hours=1)
# A double-check that isn't required (a backup's or a wild animal's answer) holds the alert
# up at most this long.
CHECK_TIMEOUT = 20

def _is_busy(err: BaseException) -> bool:
    text = str(err).lower()
    return "503" in text or "high demand" in text or "overloaded" in text


class AiMixin:
    """Asking the AI models: which one, in what order, and what they said. Part of WatchEngine."""

    def _prompt(self, cam: CameraConfig) -> tuple[str, list[dict[str, str]]]:
        now = dt_util.utcnow()
        attachments = [{"media_content_id": self.frame_media_id(cam.slug), "media_content_type": "image/jpeg"}]
        references: list[str] = []
        profiles = []
        for animal in self.animals.values():
            has_ref = self.options.get(CONF_REFERENCE_PHOTOS, True) and self.has_reference(animal)
            profiles.append(
                logic.AnimalProfile(animal.name, animal.description, animal.tips, bool(has_ref))
            )
            if has_ref:
                references.append(animal.name)
                attachments.append(
                    {"media_content_id": self.reference_media_id(animal), "media_content_type": "image/jpeg"}
                )
        absent = [a.name for a in self.animals.values() if self.is_absent(a, now)]
        visiting = [
            a.name for a in self.animals.values() if not a.priority and a.name not in absent and not a.always_strict
        ]
        prompt = logic.build_prompt(
            self.options.get(CONF_INSTRUCTIONS) or logic.DEFAULT_INSTRUCTIONS,
            location=cam.name,
            animals=profiles,
            absent=absent,
            visiting=visiting,
            wildlife=self.wildlife,
            unknown_kinds=sorted({a.species.lower() for a in self.animals.values()}) or ["cat", "dog"],
            extra_rules=" ".join(
                [self.options.get(CONF_EXTRA_RULES, "")]
                + ([f"ABOUT THIS CAMERA'S VIEW: {cam.ai_notes}"] if cam.ai_notes else [])
                + [
                    f"{name}: {COMMON_WILDLIFE[name][2]}"
                    for name in COMMON_WILDLIFE
                    if name.lower() in self.pests and COMMON_WILDLIFE[name][2]
                ]
            ).strip(),
            references=references,
        )
        return f"{prompt}\n{logic.BOX_REQUEST}", attachments

    def _model_label(self, entity_id: str, index: int) -> str:
        state = self.hass.states.get(entity_id)
        label = state.name if state and state.name else entity_id
        if entity_id in self.options.get(CONF_PAID, []):
            return f"{label} (last resort)"
        return f"{label} (backup)" if index else label

    def _chain(self, key: str, free_only: bool = False) -> list[str]:
        """The models in a list, paid ones always last (in their order)."""
        chain = list(self.options.get(key) or [])
        paid = set(self.options.get(CONF_PAID) or [])
        if free_only:
            chain = [m for m in chain if m not in paid]
        return [m for m in chain if m not in paid] + [m for m in chain if m in paid]

    def main_model_resting(self) -> bool:
        """Outside the main model's hours its daily quota is saved for the busy hours."""
        start = dt_util.parse_time(self.options.get(CONF_MAIN_START) or "")
        end = dt_util.parse_time(self.options.get(CONF_MAIN_END) or "")
        if start is None or end is None or start == end:
            return False
        return not logic.in_time_window(dt_util.now().time(), start, end)

    async def _identify_capped(self, cam: CameraConfig, *, free_only: bool = False) -> tuple[logic.Verdict, str]:
        """_identify with a cap on the whole chain: past it, what had been said is decided."""
        said: dict[str, Any] = {}
        try:
            async with asyncio.timeout(IDENTIFY_CAP_SECONDS):
                return await self._identify(cam, said, free_only=free_only)
        except TimeoutError:
            _LOGGER.warning(
                "%s: the AI took over %s s, deciding on what it had said", cam.name, IDENTIFY_CAP_SECONDS
            )
            return self._decide(said)

    def _decide(self, said: dict[str, Any]) -> tuple[logic.Verdict, str]:
        verdict = logic.decide(
            said.get("first", ""),
            said.get("second", ""),
            self.rules,
            self.strict_keys(),
            unconfirmed=said.get("unconfirmed", False),
        )
        if said.get("unchecked"):
            verdict = replace(verdict, unchecked=True)
        box = said.get("second_box") if said.get("second") else said.get("first_box")
        if box and verdict.animal.lower() not in logic.NOT_VISITORS:
            verdict = replace(verdict, box=box)
        models = said.get("first_label") or "none answered"
        if said.get("second_label"):
            models += f" + {said['second_label']}"
        self.data["ai"]["last_models"] = models
        return verdict, models

    async def _identify(
        self, cam: CameraConfig, said: dict[str, Any] | None = None, *, free_only: bool = False
    ) -> tuple[logic.Verdict, str]:
        """Ask the chain. Each answer is written into `said` as it arrives, so a caller that
        gives up early can still decide on what was said."""
        said = {} if said is None else said
        prompt, attachments = self._prompt(cam)
        priority = {a.key for a in self.animals.values() if a.priority or self.missing_mode(a)}
        strict = self.strict_keys()

        first, first_model, first_label, from_backup = "", None, "", False
        order = list(enumerate(self._chain(CONF_FIRST_LOOK)))
        if order and self.main_model_resting():
            # Resting: the main model goes after the free backups, still before paid ones.
            paid = set(self.options.get(CONF_PAID) or [])
            main = order.pop(0)
            at = next((i for i, (_, m) in enumerate(order) if m in paid), len(order))
            order.insert(at, main)
        awake = set(self._awake([m for _, m in order]))
        order = [(i, m) for i, m in order if m in awake]
        started = time.monotonic()

        async def first_look(models: list[tuple[int, str]]) -> bool:
            nonlocal first, first_model, first_label, from_backup
            found = await self._first_answer(models, prompt, attachments)
            if found is None:
                return False
            raw, index, model = found
            first, first_model, first_label = logic.tidy(raw), model, self._model_label(model, index)
            from_backup = index > 0
            said.update(first=first, first_label=first_label, first_box=logic.parse_box(raw))
            return True

        if not await first_look(order) and not free_only:
            # Nobody answered: the paid models (from either list) have a go, then, if there's
            # still time, the first look once more (a burst of checks can hit free limits).
            tried = {m for _, m in order}
            paid = [
                m
                for m in dict.fromkeys(self._chain(CONF_FIRST_LOOK) + self._chain(CONF_SECOND_OPINION))
                if m in set(self.options.get(CONF_PAID) or []) and m not in tried
            ]
            last_resort = [(len(order) + i, m) for i, m in enumerate(paid)]
            if not await first_look(last_resort) and order:
                left = IDENTIFY_CAP_SECONDS - (time.monotonic() - started)
                if left > NO_ANSWER_RETRY_SECONDS + 2 * AI_TIMEOUT:
                    await asyncio.sleep(NO_ANSWER_RETRY_SECONDS)
                    await first_look(order)

        # A backup's answer that names an animal is always double-checked, by free models
        # only (paid models are kept for the cases the rules call for).
        special = logic.needs_second_opinion(first, priority, strict)
        # Wildlife that alerts (a raccoon, a fox; not a bird or a deer) is double-checked too:
        # it's rare, and a cat called a pest sends a wrong pest alert.
        # Free models only, like a backup's check.
        answer = logic.Answer.parse(first)
        wild_check = bool(answer and answer.name not in logic.HARMLESS and self.is_wildlife(answer.name))
        backup_check = from_backup and logic.names_animal(first)
        second, second_label = "", ""
        said["unconfirmed"] = backup_check
        # Set before the second opinion is asked: if the time cap ends the wait, a priority
        # animal nobody double-checked is held as unchecked, as when the second model fails.
        said["unchecked"] = bool(answer and answer.name in priority)
        if special or backup_check or wild_check:
            chain = self._chain(CONF_SECOND_OPINION, free_only=not special)
            others = [m for m in chain if m != first_model]
            # When only a nice-to-have check is left, a resting model isn't asked at all:
            # the alert would wait for an answer that probably isn't coming.
            awake = set(self._awake(others)) if special else {m for m in others if not self._is_resting(m)}
            # A model never second-guesses itself; resting models are skipped.
            order = [(i, m) for i, m in enumerate(chain) if m in awake]
            for pos, (index, model) in enumerate(order):
                if index and first_model is None:
                    break  # nobody answered the first look: only the main second model tries
                raw = await self._ask(
                    model, prompt, attachments, last=special and pos == len(order) - 1,
                    limit=AI_TIMEOUT if special else CHECK_TIMEOUT,
                )
                if raw.strip():
                    second, second_label = logic.tidy(raw), self._model_label(model, index)
                    said.update(second=second, second_label=second_label, second_box=logic.parse_box(raw))
                    break
        # A priority animal that no second model could check (all down, out of free
        # uses, no internet) still alerts, but isn't counted until someone confirms it.
        said["unchecked"] = bool(answer and answer.name in priority and not second)

        return self._decide(said)

    async def _first_answer(
        self, models: list[tuple[int, str]], prompt: str, attachments: list[dict[str, str]]
    ) -> tuple[str, int, str] | None:
        """The first answer from these models, asked in order: the next one when the one
        before failed, or (free models only) alongside it when it is slow. A slow one is
        left to finish, so it is still counted and rested if it times out."""
        hedge = float(self.options.get(CONF_HEDGE_SECONDS) or 0)
        paid = set(self.options.get(CONF_PAID) or [])
        waiting = list(models)
        running: dict[asyncio.Task, tuple[int, str]] = {}

        def ask_next() -> None:
            index, model = waiting.pop(0)
            ask = self._ask(model, prompt, attachments, last=not waiting)
            task = self.entry.async_create_background_task(self.hass, ask, f"{DOMAIN} ask {model}")
            running[task] = (index, model)

        try:
            while waiting or running:
                if not running:
                    ask_next()
                # Money is only spent in turn, never to save time.
                may_add = bool(
                    hedge > 0 and waiting and waiting[0][1] not in paid
                    and not any(model in paid for _i, model in running.values())
                )
                done, _ = await asyncio.wait(
                    running, timeout=hedge if may_add else None, return_when=asyncio.FIRST_COMPLETED
                )
                if not done:
                    ask_next()
                    continue
                for task in [t for t in running if t in done]:
                    index, model = running.pop(task)
                    if (raw := task.result()).strip():
                        return raw, index, model
        except asyncio.CancelledError:  # the identify cap (or shutdown)
            for task in running:
                task.cancel()
            raise
        return None

    def _ai_stats(self, model: str) -> dict[str, Any]:
        ai = self.data["ai"]
        today = dt_util.now(ZoneInfo(QUOTA_TZ)).date().isoformat()
        if ai.get("day") != today:
            ai["day"] = today
            ai["models"] = {}
        return ai["models"].setdefault(model, {"calls": 0, "answers": 0, "errors": 0})

    def _awake(self, models: list[str]) -> list[str]:
        """The models not resting after an overload or a timeout; all of them when every one
        is (better a slow answer than none)."""
        return [m for m in models if not self._is_resting(m)] or models

    def _is_resting(self, model: str) -> bool:
        until = self._resting.get(model)
        return until is not None and until > dt_util.utcnow()

    async def _ask(
        self, model: str, prompt: str, attachments: list[dict[str, str]], last: bool = False,
        limit: float = AI_TIMEOUT,
    ) -> str:
        answer = await self._ask_once(model, prompt, attachments, limit)
        if answer is None and last:  # busy, and no other model left: one quick retry
            await asyncio.sleep(BUSY_RETRY_SECONDS)
            answer = await self._ask_once(model, prompt, attachments, limit)
        return answer or ""

    async def _ask_once(
        self, model: str, prompt: str, attachments: list[dict[str, str]], limit: float = AI_TIMEOUT
    ) -> str | None:
        """The model's text; "" for no answer (a timeout too: asking again would cost as long
        again); None when it was only busy."""
        stats = self._ai_stats(model)
        stats["calls"] += 1
        asked = time.monotonic()
        try:
            async with asyncio.timeout(limit):
                response = await self.hass.services.async_call(
                    "ai_task",
                    "generate_data",
                    {
                        "entity_id": model,
                        "task_name": TASK_NAME,
                        "instructions": prompt,
                        "attachments": attachments,
                    },
                    blocking=True,
                    return_response=True,
                )
        except asyncio.CancelledError:  # the identify cap (or shutdown) stopped the chain
            stats["errors"] += 1
            stats["last_error"] = "Cut off by the time limit"
            stats["last_error_at"] = _iso(dt_util.utcnow())
            raise
        except Exception as err:  # noqa: BLE001 - every failure falls through to the next model
            stats["errors"] += 1
            stats["last_error"] = str(err)[:200] or type(err).__name__
            stats["last_error_at"] = _iso(dt_util.utcnow())
            _LOGGER.info("%s gave no answer: %s", model, stats["last_error"])
            if model == self._nas_ai():
                self._helper_result("nas_ai", stats["last_error"])
            if isinstance(err, TimeoutError) or _is_busy(err):
                fails = self._rest_fails[model] = self._rest_fails.get(model, 0) + 1
                rest = min(MODEL_REST * 2 ** min(fails - 1, 5), MODEL_REST_MAX)
                self._resting[model] = dt_util.utcnow() + rest
                stats["resting_until"] = _iso(self._resting[model])
                return None if _is_busy(err) else ""
            return ""
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, str):
            stats["errors"] += 1
            stats["last_error"] = "No text in the reply"
            stats["last_error_at"] = _iso(dt_util.utcnow())
            return ""
        self._rest_fails.pop(model, None)
        if model == self._nas_ai():
            self._helper_result("nas_ai", None)
        stats["answers"] += 1
        stats["last_answer_at"] = _iso(dt_util.utcnow())
        took = [*stats.get("seconds", []), round(time.monotonic() - asked, 1)][-20:]
        stats["seconds"], stats["typical_seconds"] = took, round(median(took), 1)
        return data
