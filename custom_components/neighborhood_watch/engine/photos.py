"""Where photos are kept, saved training photos, and each animal's picture."""
from __future__ import annotations

import logging
import asyncio
from bisect import bisect_left
from datetime import datetime
from pathlib import Path
from secrets import token_hex
from typing import Any

from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.util import dt as dt_util

from .. import dataset
from ..const import (
    PICTURES_KEPT,
    CONF_DATASET,
    CONF_DATASET_FULL,
    CONF_DATASET_DIR,
    CONF_PUBLIC_URL,
    DOMAIN,
    MEDIA_SUBDIR,
    UNSAVED_MAX,
    WWW_SUBDIR,
)
from .files import (
    _dt,
    _iso,
    _read,
    _restore_previous,
    _row_time,
    _write,
    async_snapshot,
    remove_file,
    save_reference,
)
from .models import AnimalConfig, CameraConfig

_LOGGER = logging.getLogger(__package__)


class PhotosMixin:
    """Where photos are kept, saved training photos, and each animal's picture. Part of WatchEngine."""

    def frame_path(self, slug: str) -> Path:
        return self._media_root / "frames" / f"{slug}.jpg"

    def frame_media_id(self, slug: str) -> str:
        return f"media-source://media_source/{self._media_key}/{MEDIA_SUBDIR}/frames/{slug}.jpg"

    def reference_path(self, animal: AnimalConfig) -> Path:
        return self._media_root / "reference" / f"{animal.slug}.jpg"

    def reference_media_id(self, animal: AnimalConfig) -> str:
        return f"media-source://media_source/{self._media_key}/{MEDIA_SUBDIR}/reference/{animal.slug}.jpg"

    def photo_path(self, animal: AnimalConfig) -> Path:
        return self._photo_root / "photos" / f"{animal.slug}.jpg"

    def _photo_lock(self, animal: AnimalConfig) -> asyncio.Lock:
        """A new photo and a correction's undo never touch one animal's files at once."""
        return self._photo_locks.setdefault(animal.slug, asyncio.Lock())

    @property
    def dataset_root(self) -> Path:
        custom = (self.options.get(CONF_DATASET_DIR) or "").strip()
        return Path(custom) if custom else self._media_root / "dataset"

    async def async_move_training_data(self, sources: list[str] | None = None) -> int:
        """Bring samples saved elsewhere (the default folder, or folders given) into the
        current training folder, e.g. after pointing it at a NAS."""
        folders = [Path(p) for p in sources or []] or [self._media_root / "dataset"]
        moved = 0
        for folder in folders:
            moved += await self.hass.async_add_executor_job(dataset.move_all, folder, self.dataset_root)
        self._notify()
        return moved

    @property
    def _www_secret(self) -> str:
        """A random folder name: /local needs no login, so the picture URLs mustn't be
        guessable from a camera's name."""
        return self.data.setdefault("www_secret", token_hex(16))

    def www_path(self, slug: str) -> Path:
        return self._www_root / self._www_secret / f"{slug}.jpg"

    def image_url(self, slug: str, at: datetime) -> str:
        base = (self.options.get(CONF_PUBLIC_URL) or "").rstrip("/")
        if not base:
            try:
                base = get_url(self.hass, allow_internal=False, prefer_external=True)
            except NoURLAvailableError:
                try:
                    base = get_url(self.hass)
                except NoURLAvailableError:
                    base = ""
        return f"{base}/local/{WWW_SUBDIR}/{self._www_secret}/{slug}.jpg?t={int(at.timestamp())}"

    async def _save_sample(self, day: str, sid: str, frame: bytes, meta: dict[str, Any]) -> None:
        """Save a checked photo with its record. When the photo folder can't be written (a
        network share that dropped, a full disk) the photo is kept in memory and tried
        again every minute, so a short outage doesn't leave sightings with no photo; and it
        is said in the log, once, instead of failing quietly."""
        full = bool(self.options.get(CONF_DATASET_FULL))
        try:
            await self.hass.async_add_executor_job(dataset.save_sample, self.dataset_root, day, sid, frame, meta, full)
        except Exception as err:  # noqa: BLE001 - training data is best-effort
            if not self._unsaved:
                _LOGGER.warning(
                    "Saved photos can't be written to %s (%s). Photos are kept in memory and tried again every minute.",
                    self.dataset_root, err,
                )
            self._unsaved.append((day, sid, frame, meta, full))
            del self._unsaved[:-UNSAVED_MAX]  # the oldest give way
            return
        if self._unsaved:
            await self._flush_unsaved()

    async def _flush_unsaved(self) -> None:
        """Try the photos that couldn't be saved again, oldest first, until one still can't."""
        if self._flushing or not self._unsaved:
            return
        self._flushing = True
        try:
            while self._unsaved:
                day, sid, frame, meta, full = self._unsaved[0]
                try:
                    await self.hass.async_add_executor_job(
                        dataset.save_sample, self.dataset_root, day, sid, frame, meta, full
                    )
                except Exception:  # noqa: BLE001 - still down: next minute
                    return
                self._unsaved.pop(0)
            _LOGGER.info("Saved photos can be written again; every kept photo is saved.")
        finally:
            self._flushing = False

    async def _real_photo(self, subject: AnimalConfig) -> None:
        """Set the animal's photo to its last real one: the frame of its newest counted
        sighting, else the newest saved photo a person confirmed as it. None of either: no
        photo (the card shows its sprite)."""
        state = self.animal_state(subject)
        photo = self.photo_path(subject)
        frame, at = None, None
        if not self.options.get(CONF_DATASET, True):
            # No saved photos to look in: the one photo kept from before, if any.
            rows = self.counted_sightings(subject)
            try:
                async with self._photo_lock(subject):
                    restored = await self.hass.async_add_executor_job(_restore_previous, photo)
            except OSError:
                restored = False
            state["photo_at"] = rows[-1]["time"] if restored and rows else None
            return
        try:
            for row in reversed(self.counted_sightings(subject)):
                if not row.get("day"):
                    continue
                frame = await self.hass.async_add_executor_job(
                    dataset.read_frame, self.dataset_root, row["day"], row["id"]
                )
                if frame:
                    at = row["time"]
                    break
            if frame is None:
                found = await self.hass.async_add_executor_job(
                    dataset.latest_confirmed, self.dataset_root, {subject.name}
                )
                if subject.name in found:
                    day, sid, stamp = found[subject.name]
                    frame = await self.hass.async_add_executor_job(dataset.read_frame, self.dataset_root, day, sid)
                    at = _iso(_dt(stamp)) or stamp
            async with self._photo_lock(subject):
                if frame:
                    await self.hass.async_add_executor_job(_write, photo, frame)
                else:
                    await self.hass.async_add_executor_job(remove_file, photo)
        except OSError as err:
            _LOGGER.warning("%s: the photo wasn't put back: %s", subject.name, err)
            frame = None
        state["photo_at"] = at if frame else None

    async def _fill_missing_photos(self) -> None:
        """Animals with no photo (never seen since, or theirs was taken away) get their last
        real one, once after start."""
        for animal in list(self.animals.values()):
            if not self.animal_state(animal).get("photo_at"):
                await self._real_photo(animal)
        self._save()
        self._notify()

    async def _follow_renames(self) -> None:
        """A renamed animal keeps its history: its sightings and its saved photos' labels
        take the new name (they are matched by name; the name each animal had is kept)."""
        renamed: dict[str, str] = {}
        for animal in self.animals.values():
            state = self.animal_state(animal)
            was = state.get("name")
            if was and was != animal.name:
                renamed[was] = animal.name
            state["name"] = animal.name
        if not renamed:
            return
        swap = {**renamed, **{f"not:{old}": f"not:{new}" for old, new in renamed.items()}}
        for row in self.sightings():
            for key in ("animal", "label"):
                if row.get(key) in swap:
                    row[key] = swap[row[key]]
        if self.options.get(CONF_DATASET, True):
            try:
                await self.hass.async_add_executor_job(dataset.rename_labels, self.dataset_root, swap)
            except Exception as err:  # noqa: BLE001 - the saved photos are best-effort
                _LOGGER.warning("Saved photos not relabelled after a rename: %s", err)
        self._save()

    async def async_picture(self, day: str, sid: str, variant: str, version: str = "") -> bytes | None:
        """A sighting's photo as the card asks for it: "crop" (small, around the animal),
        "small" (small, whole), "full" (as saved) or the screen-sized whole. All but "full"
        are kept in memory."""
        key = (day, sid, variant, version)
        if found := self._pictures.get(key):
            self._pictures.move_to_end(key)
            return found
        # Asked for while it is already being made (ahead of time, or by the same card twice).
        task = self._making.get(key)
        if task is None:
            task = self._making[key] = self.hass.async_create_task(self._make_picture(key), f"{DOMAIN} picture")
            task.add_done_callback(lambda _t: self._making.pop(key, None))
        return await asyncio.shield(task)

    async def _make_picture(self, key: tuple[str, str, str, str]) -> bytes | None:
        day, sid, variant, _version = key
        read = {
            "crop": dataset.read_small, "small": dataset.read_thumb, "full": dataset.read_frame,
        }.get(variant, dataset.read_view)
        try:
            picture = await self.hass.async_add_executor_job(read, self.dataset_root, day, sid)
        except OSError:  # the photo folder is away
            return None
        if picture is not None and variant != "full":
            self._keep_picture(key, picture)
        return picture

    def _keep_picture(self, key: tuple[str, str, str, str], picture: bytes) -> None:
        self._pictures[key] = picture
        self._pictures.move_to_end(key)
        held = sum(len(p) for p in self._pictures.values())
        while held > PICTURES_KEPT and len(self._pictures) > 1:
            held -= len(self._pictures.popitem(last=False)[1])

    async def async_warm(self, day: str, sid: str, variants: tuple[str, ...], version: str = "") -> None:
        """Sizes of a photo made ahead of being asked for, reading the photo once."""
        missing = [v for v in variants if (day, sid, v, version) not in self._pictures and (day, sid, v, version) not in self._making]
        if not missing:
            return
        try:
            made = await self.hass.async_add_executor_job(dataset.read_variants, self.dataset_root, day, sid, missing)
        except OSError:
            return
        for variant, picture in made.items():
            self._keep_picture((day, sid, variant, version), picture)

    async def _warm_lists(self) -> None:
        """The pictures of what the card lists first (To review, Needs a box), made ahead and
        one at a time, so opening the card or a photo doesn't wait for a small computer to
        read and shrink them."""
        if self._warming or not self.options.get(CONF_DATASET, True):
            return
        self._warming = True
        try:
            for n, row in enumerate(self.review_queue()[:12]):
                if row.get("day"):
                    version = str(self.photo_version(row) or "")
                    await self.async_warm(row["day"], row["id"], ("crop", "") if n < 4 else ("crop",), version)
                    await asyncio.sleep(0.05)
            for n, item in enumerate(self.need_box[:12]):
                await self.async_warm(item["day"], item["id"], ("small", "") if n < 3 else ("small",))
                await asyncio.sleep(0.05)
        finally:
            self._warming = False

    def photo_sighting(self, animal: AnimalConfig) -> str | None:
        """The id of the sighting the animal's photo came from (the card shows its crop)."""
        at = self.animal_state(animal).get("photo_at")
        if not at:
            return None
        rows = self.sightings()
        i = bisect_left(rows, at, key=_row_time)  # each check has its own snapshot time
        return rows[i].get("id") if i < len(rows) and rows[i].get("time") == at else None

    def photo_version(self, row: dict[str, Any] | None) -> int | None:
        """Changes when the box drawn on a sighting's photo does, so its crop is loaded anew."""
        if not row:
            return None
        return row.get("box_at") or (1 if row.get("box") else None)

    def _scan_references(self) -> None:
        self.references = {}
        for animal in self.animals.values():
            path = self.reference_path(animal)
            if path.exists():
                self.references[animal.slug] = datetime.fromtimestamp(path.stat().st_mtime, dt_util.UTC)

    def has_reference(self, animal: AnimalConfig) -> bool:
        return animal.slug in self.references

    def reference_at(self, animal: AnimalConfig) -> datetime | None:
        return self.references.get(animal.slug)

    async def async_set_reference(self, animal: AnimalConfig, camera: CameraConfig | None) -> str:
        """Use the animal's last photo (or a fresh snapshot) as its reference photo."""
        if camera is not None:
            try:
                content: bytes | None = await async_snapshot(self.hass, camera.camera)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("%s: snapshot for a reference photo failed: %s", camera.name, err)
                return "snapshot_failed"
        else:
            content = await self.hass.async_add_executor_job(_read, self.photo_path(animal))
        if not content:
            return "no_photo"
        await self.hass.async_add_executor_job(save_reference, content, self.reference_path(animal))
        self.references[animal.slug] = dt_util.utcnow()
        self._notify()
        return "ok"
