"""The record of sightings: wildlife, activity and the night summary."""
from __future__ import annotations

import logging
from bisect import insort
from datetime import datetime, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

from .. import dataset, logic
from ..const import CONF_DATASET, CONF_DATASET_GB, CONF_ON_CAMERA_MINUTES, DOMAIN, SIGHTING_DAYS, SIGHTING_MAX
from .files import _dt, _iso, _row_time

_LOGGER = logging.getLogger(__package__)


class HistoryMixin:
    """The record of sightings: wildlife, activity and the night summary. Part of WatchEngine."""

    def wildlife_now(self, pests_only: bool = False) -> dict[str, Any] | None:
        """The wildlife on camera right now (a sure sighting within the on-camera window)."""
        now = dt_util.utcnow()
        since = now - timedelta(minutes=float(self.options.get(CONF_ON_CAMERA_MINUTES, 10)))
        pests = self.pests
        for s in reversed(self.sightings()):
            at = _dt(s.get("time")) or now
            if at < since:
                return None
            name = s.get("animal") or ""
            if (
                s.get("wrong")
                or s.get("scan")
                or s.get("confidence") == logic.LOW
                or not self.is_wildlife(name)
                or name.lower() in logic.HARMLESS
                or (pests_only and name.lower() not in pests)
            ):
                continue
            return {"animal": name, "camera": s.get("where"), "time": s.get("time")}
        return None

    def wildlife_seen(self, now: datetime | None = None) -> dict[str, dict[str, Any]]:
        """Every wildlife kind seen (last 30 days)."""
        if now is None:
            return self._summary("wildlife", lambda: self.wildlife_seen(dt_util.utcnow()))
        night = self.night_start()
        week = now - timedelta(days=7)
        pests = self.pests
        kinds: dict[str, dict[str, Any]] = {}
        for s in self.sightings():
            name = s.get("animal") or ""
            if s.get("wrong") or s.get("scan") or not self.is_wildlife(name):
                continue
            at = _dt(s.get("time")) or now
            k = kinds.setdefault(
                name, {"tonight": 0, "week": 0, "pest": name.lower() in pests}
            )
            k.update(last_seen=_iso(at), where=s.get("where"), sighting_id=s.get("id"))
            k["possible"] = s.get("confidence") == logic.LOW and not s.get("user")
            if night is None or at > night:
                k["tonight"] += 1
            if at > week:
                k["week"] += 1
        return dict(sorted(kinds.items(), key=lambda kv: kv[1]["last_seen"], reverse=True))

    def unknown_seen(self, now: datetime | None = None) -> dict[str, dict[str, Any]]:
        """Every unknown animal kind seen ('Unknown Cat'), with the coat of its latest sighting
        that described one."""
        if now is None:
            return self._summary("unknown", lambda: self.unknown_seen(dt_util.utcnow()))
        night = self.night_start()
        week = now - timedelta(days=7)
        kinds: dict[str, dict[str, Any]] = {}
        for s in self.sightings():
            name = s.get("animal") or ""
            if s.get("wrong") or s.get("scan") or not logic.is_unknown(name):
                continue
            at = _dt(s.get("time")) or now
            k = kinds.setdefault(name, {"tonight": 0, "week": 0, "pattern": "na", "base": "na", "description": ""})
            k.update(last_seen=_iso(at), where=s.get("where"), sighting_id=s.get("id"))
            k["possible"] = s.get("confidence") == logic.LOW and not s.get("user")
            if s.get("description") or s.get("pattern", "na") != "na" or s.get("base", "na") != "na":
                k.update(pattern=s.get("pattern") or "na", base=s.get("base") or "na", description=s.get("description") or "")
            if night is None or at > night:
                k["tonight"] += 1
            if at > week:
                k["week"] += 1
        return dict(sorted(kinds.items(), key=lambda kv: kv[1]["last_seen"], reverse=True))

    def activity(self, days: int = 7, limit: int = 400) -> list[dict[str, Any]]:
        """The card's Activity list: visits of the last days, each with its photos."""
        visits = logic.activity(self.sightings(), dt_util.utcnow() - timedelta(days=days))[:limit]
        for visit in visits:
            rows = visit.pop("rows")
            visit["photos"] = [
                {
                    "id": r["id"], "time": r["time"], "animal": r.get("animal"), "where": r.get("where", ""),
                    **({"v": v} if (v := self.photo_version(r)) else {}),
                }
                for r in rows[-12:]
                if r.get("day") and r.get("id")
            ]
        return visits

    def _add_sighting(self, row: dict[str, Any]) -> None:
        """Rows are kept in time order. Every time is the same UTC ISO format, so the
        strings sort like the times."""
        insort(self.sightings(), row, key=_row_time)

    def _prune(self, now: datetime) -> None:
        """Sightings are kept in time order with UTC ISO times: the old ones are a
        prefix, and comparing the strings finds its end."""
        rows = self.sightings()
        cutoff = _iso(now - timedelta(days=SIGHTING_DAYS)) or ""
        old = next((i for i, s in enumerate(rows) if _row_time(s) >= cutoff), len(rows))
        if drop := max(old, len(rows) - SIGHTING_MAX):
            del rows[:drop]

    def build_summary(self, now: datetime | None = None) -> logic.Summary:
        now = now or dt_util.utcnow()
        since = self.night_start()
        summary = self._summarise(since, now)
        if self.options.get(CONF_DATASET, True):
            limit = int(float(self.options.get(CONF_DATASET_GB, 5)) * 1024**3)
            self.entry.async_create_background_task(
                self.hass, self._prune_dataset(limit), f"{DOMAIN} dataset prune"
            )
        self.data["summary"] = {
            "text": summary.text,
            "lines": summary.lines,
            "counts": summary.counts,
            "places": summary.places,
            "built_at": _iso(now),
            "night_started": _iso(since),
        }
        self.data["last_summary_at"] = _iso(now)
        self._save()
        self._notify()
        return summary

    def _summarise(self, since: datetime | None, until: datetime) -> logic.Summary:
        """A night's sightings as text. One you reviewed and weren't sure of is only possible."""
        entries = [
            (
                s["animal"],
                s.get("where", ""),
                s.get("user") == "unsure" or (bool(s.get("possible")) and not s.get("user")),
            )
            for s in self.sightings()
            if s.get("log")
            and not s.get("wrong")
            and (since is None or (_dt(s.get("time")) or until) > since)
            and (_dt(s.get("time")) or until) <= until
        ]
        order = [a.name for a in self.animals.values()]
        order += [n for n in dict.fromkeys(e[0] for e in entries) if n not in order and self.is_wildlife(n)]
        return logic.summarize(entries, order)

    def _refresh_summary(self) -> None:
        """The last night summary again, after an answer changed what was in that night."""
        stored = self.data.get("summary")
        built = _dt((stored or {}).get("built_at"))
        if not stored or built is None:
            return
        summary = self._summarise(_dt(stored.get("night_started")), built)
        stored.update(text=summary.text, lines=summary.lines, counts=summary.counts, places=summary.places)

    async def _prune_dataset(self, limit: int) -> None:
        try:
            await self.hass.async_add_executor_job(dataset.prune, self.dataset_root, limit)
        except OSError as err:  # training data is best-effort
            _LOGGER.debug("Training data not pruned: %s", err)
