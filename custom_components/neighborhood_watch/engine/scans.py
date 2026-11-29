"""Bulk scans of saved footage."""
from __future__ import annotations

import logging
import asyncio
from typing import Any
from uuid import uuid4
import aiohttp

from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from .. import logic
from ..const import CONF_DATASET, DOMAIN
from .files import _iso, _write, remove_file
from .models import CameraConfig

_LOGGER = logging.getLogger(__package__)

SCAN_VISITS_KEPT = 50  # per stored scan


class ScansMixin:
    """Bulk scans of saved footage. Part of WatchEngine."""

    async def async_scan(self, folder: str, identify: bool = True, limit: int = 50) -> str:
        """Start a bulk scan of a folder on the detector's machine; returns the scan id.

        The detector finds the animal moments (visits); each visit's best frame is then named
        by the same AI chain as a camera check, joins the review queue and the training data,
        and the names go into the report written next to the files.
        """
        url = self._detector_url()
        if not url:
            raise ValueError("no_detector")
        session = async_get_clientsession(self.hass)
        try:
            async with asyncio.timeout(30):
                response = await session.post(f"{url}/scan", json={"path": folder})
                body = await response.json()
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            raise ValueError(f"the detector did not answer ({err or type(err).__name__})") from err
        if not isinstance(body, dict):
            body = {}
        if response.status != 200 or "id" not in body:
            raise ValueError(body.get("error") or f"detector answered {response.status}")
        sid = body["id"]
        self.data.setdefault("scans", {})[sid] = {
            "id": sid,
            "folder": folder,
            "state": "scanning",
            "started": _iso(dt_util.utcnow()),
        }
        self._prune_scans()
        self._save()
        self._notify()
        self.entry.async_create_background_task(
            self.hass, self._follow_scan(sid, identify, limit), f"{DOMAIN} scan {sid}"
        )
        return sid

    def _prune_scans(self) -> None:
        scans = self.data.setdefault("scans", {})
        for old in list(scans)[:-20]:
            scans.pop(old, None)

    def latest_scan(self) -> dict[str, Any] | None:
        scans = self.data.get("scans") or {}
        return scans[list(scans)[-1]] if scans else None

    async def _follow_scan(self, sid: str, identify: bool, limit: int) -> None:
        url = self._detector_url()
        session = async_get_clientsession(self.hass)
        record = self.data["scans"][sid]
        try:
            status: dict[str, Any] = {}
            failed = 0
            for _ in range(6 * 60 * 12):  # up to 12 hours
                try:
                    async with asyncio.timeout(30):
                        async with session.get(f"{url}/scan/{sid}") as response:
                            if response.status == 404:  # the detector restarted and forgot this scan
                                status = {"state": "error", "error": "The detector restarted during the scan."}
                                break
                            response.raise_for_status()
                            status = await response.json()
                    failed = 0
                except Exception:  # noqa: BLE001 - one slow or broken answer doesn't end a long scan
                    failed += 1
                    if failed >= 6:
                        raise
                    await asyncio.sleep(5)
                    continue
                record.update(
                    files_total=status.get("files_total"), files_done=status.get("files_done")
                )
                async_dispatcher_send(self.hass, self.scan_signal)  # progress: the scan sensor only
                if status.get("state") in ("done", "error"):
                    break
                await asyncio.sleep(5)
            visits = status.get("visits") or []
            names: dict[str, dict[str, str]] = {}
            results = []
            for visit in visits:
                entry = {k: visit.get(k) for k in ("n", "file", "kind", "start", "end", "confidence")}
                if identify and len(names) < limit:
                    named = await self._name_visit(sid, visit, record["folder"])
                    if named:
                        names[str(visit["n"])] = {"animal": named["animal"], "confidence": named["confidence"]}
                        entry.update(named)
                results.append(entry)
            report = None
            if status.get("state") == "done":
                try:  # the report is an extra: without it the visits and names still stand
                    async with asyncio.timeout(120):
                        async with session.post(f"{url}/scan/{sid}/report", json={"names": names}) as response:
                            report = (await response.json()).get("report")
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("Scan %s: no report: %s", sid, err)
            tally: dict[str, int] = {}
            for entry in results:
                key = entry.get("animal") or "animal"
                tally[key] = tally.get(key, 0) + 1
            record.update(
                state=status.get("state", "error"),
                error=status.get("error") or None,
                finished=_iso(dt_util.utcnow()),
                visits=results[:SCAN_VISITS_KEPT],  # the tally covers them all
                visits_total=len(results),
                tally=tally,
                report=report,
            )
            await self._scan_done_alert(record)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Scan %s failed: %s", sid, err)
            record.update(state="error", error=str(err)[:200], finished=_iso(dt_util.utcnow()))
        self._save()
        self._notify()

    async def _name_visit(self, sid: str, visit: dict[str, Any], folder: str) -> dict[str, Any] | None:
        """Identify one visit's best frame like a camera check (without tracking)."""
        url = self._detector_url()
        async with asyncio.timeout(60):
            async with async_get_clientsession(self.hass).get(f"{url}/scan/{sid}/frame/{visit['n']}") as response:
                if response.status != 200:
                    return None
                frame = await response.read()
        slug = f"scan_{sid}_{visit['n']}"
        place = f"{folder}/{visit['file']}"
        cam = CameraConfig("", f"scan of {place}", slug, "", [], [], logic.Cooldown(), [])
        await self.hass.async_add_executor_job(_write, self.frame_path(slug), frame)
        try:
            # Old footage: the local model when it's sure, else free AI models only.
            verdict, models = await self._name(cam, await self._detect(frame), free_only=True)
        finally:
            await self.hass.async_add_executor_job(remove_file, self.frame_path(slug))
        now = dt_util.utcnow()
        row_id = uuid4().hex[:10]
        day = dt_util.as_local(now).date().isoformat()
        self._add_sighting(
            {
                "id": row_id,
                "day": day,
                "time": _iso(now),
                "camera": f"scan:{sid}",
                "where": place,
                "animal": verdict.animal,
                "confidence": verdict.confidence,
                "counted": False,
                "log": False,
                "scan": sid,
            }
        )
        self._prune(now)
        if self.options.get(CONF_DATASET, True):
            meta = {
                "id": row_id,
                "time": _iso(now),
                "source": "scan",
                "file": place,
                "video_seconds": [visit.get("start"), visit.get("end")],
                "ai_animal": verdict.animal,
                "ai_confidence": verdict.confidence,
                "first_look_said": verdict.first_look_said,
                "second_opinion_said": verdict.second_opinion_said,
                "models_used": models,
                "label": None,
                **({"named_by": "local"} if models.startswith("Local model") else {}),
                **({"ai_box": [round(c, 4) for c in verdict.box]} if verdict.box else {}),
            }
            await self._save_sample(day, row_id, frame, meta)
        return {"animal": verdict.animal, "confidence": verdict.confidence, "sighting_id": row_id}
