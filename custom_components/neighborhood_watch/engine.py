"""The watch engine: cameras → snapshot → AI chain → verdict → tracking and the sighting event.

Each camera takes its snapshot, asks the local detector and then the AI as soon as it
triggers, under a lock of its own (so cameras are checked side by side). Only the recording
runs one at a time, answers from To review included, which keeps the order of sightings. A
camera already waiting its turn is not queued twice.
"""
from __future__ import annotations

import asyncio
from bisect import bisect_left, bisect_right, insort
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import partial
import logging
from pathlib import Path
from secrets import token_hex
import shutil
import time
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import aiohttp

from homeassistant.components import camera as camera_component
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.helpers.sun import is_up
from homeassistant.util import dt as dt_util, slugify

from . import dataset, logic
from .const import (
    ACTION_PREFIX,
    AI_TIMEOUT,
    BUILTIN_KEYS,
    CONF_ALERT_AT,
    CONF_ALERTS,
    CONF_BUTTONS,
    CONF_REVIEW_PAGE,
    CONF_CRITICAL_AT,
    CONF_CRITICAL_EXCEPT,
    CONF_CRITICAL_SOUND,
    CONF_CRITICAL_VOLUME,
    CONF_DATASET,
    CONF_DATASET_FULL,
    CONF_DATASET_DIR,
    CONF_DATASET_GB,
    CONF_DETECTOR_MIN,
    CONF_DETECTOR_MODE,
    CONF_LOCAL_NAMING,
    LOCAL_FIRST,
    DISAGREE_MIN,
    LOCAL_INFO_SECONDS,
    CLEAR_ANIMAL_MAX,
    SEEN_MIN,
    LOCAL_OFF,
    CONF_DETECTOR_URL,
    DETECTOR_SKIP,
    CONF_DETER_LIGHTS,
    CONF_DETER_MINUTES,
    CONF_DETER_SOUND,
    CONF_AI_NOTES,
    CONF_ALWAYS,
    CONF_INTERVAL,
    CONF_MIN_CONFIDENCE,
    CONF_MISSING_ALERTS,
    CONF_MUTED,
    CONF_NOTIFY,
    CONF_PERSON,
    CONF_PESTS,
    CONF_CAMERAS,
    CONF_PEOPLE,
    COMMON_WILDLIFE,
    CONF_QUIET_END,
    CONF_QUIET_MODE,
    CONF_QUIET_START,
    CONF_QUIET_ZONES,
    EVENT_ACTION,
    QUIET_NONE,
    QUIET_NORMAL,
    VISIT_SLACK_MINUTES,
    CONF_ABSENT_DAYS,
    CONF_ADDED,
    CONF_ALWAYS_STRICT,
    CONF_APPEARANCE,
    CONF_SPRITE,
    CONF_BASE,
    CONF_CAMERA,
    CONF_COOLDOWN,
    CONF_DESCRIPTION,
    CONF_EXTRA_RULES,
    CONF_FIRST_LOOK,
    CONF_INSTRUCTIONS,
    CONF_MAIN_END,
    CONF_MAIN_START,
    CONF_KNOWN_LAST_SEEN,
    CONF_KNOWN_LOCATION,
    CONF_MISSING_COOLDOWN,
    CONF_NAME,
    CONF_NIGHT_END,
    CONF_NIGHT_START,
    CONF_ON_CAMERA_MINUTES,
    CONF_PAID,
    CONF_PATTERN,
    CONF_PRIORITY,
    CONF_PRIORITY_COOLDOWN,
    CONF_PUBLIC_URL,
    CONF_REFERENCE_PHOTOS,
    CONF_REOPENED_BY,
    CONF_SECOND_OPINION,
    CONF_SKIP_WHEN,
    CONF_SLUG,
    CONF_SPECIES,
    CONF_SUMMARY_TIME,
    CONF_TIPS,
    CONF_TRIGGERS,
    CONF_USE_DARK,
    CONF_WILDLIFE,
    DEFAULT_OPTIONS,
    DOMAIN,
    EVENT_SIGHTING,
    MEDIA_SUBDIR,
    PHOTO_DIR,
    QUOTA_TZ,
    EMPTY_REASONS,
    SIGHTING_DAYS,
    UNSAVED_MAX,
    SIGHTING_MAX,
    SNAPSHOT_TIMEOUT,
    STORAGE_VERSION,
    SUBENTRY_ANIMAL,
    TASK_NAME,
    WWW_SUBDIR,
)

_LOGGER = logging.getLogger(__name__)

BUSY_RETRY_SECONDS = 3
NO_ANSWER_RETRY_SECONDS = 45  # every model failed: one more try after this, if time allows
IDENTIFY_CAP_SECONDS = 150  # all AI calls of one check together
# A model that was overloaded or timed out sits out this long: under heavy demand every
# call to it would fail slowly, so the next model in the chain is asked straight away.
MODEL_REST = timedelta(minutes=10)
STREAM_FRAME_PIXELS = 3_100_000  # a frame taken from the stream is scaled down to about this many pixels (a 180° panorama keeps its height)
SNAPSHOT_RECHECK_SECONDS = 3600  # how often a camera's snapshot size is measured again
_SNAPSHOT_SMALL = f"{DOMAIN}_snapshot_small"  # hass.data: {entity_id: (small, measured at)}
SCAN_VISITS_KEPT = 50  # per stored scan


def _is_busy(err: BaseException) -> bool:
    text = str(err).lower()
    return "503" in text or "high demand" in text or "overloaded" in text


TICK = timedelta(seconds=30)


@dataclass
class CameraConfig:
    subentry_id: str
    name: str
    slug: str
    camera: str
    triggers: list[str]
    skip_when: list[str]
    cooldown: logic.Cooldown
    reopened_by: list[str]
    critical_except: frozenset[str] = frozenset()  # lower-case names that never ring here
    ai_notes: str = ""
    interval: float = 0  # minutes; 0 = only when a sensor triggers
    deter_lights: list[str] = field(default_factory=list)
    deter_minutes: float = 2
    deter_sound: dict[str, Any] | None = None

    @property
    def switch_key(self) -> str:
        return f"camera:{self.slug}"


@dataclass
class RecipientConfig:
    subentry_id: str
    name: str
    person: str | None
    notify: str
    quiet_zones: list[str]
    missing_alerts: bool
    sound: str
    volume: float
    muted: frozenset[str] = frozenset()  # lower-case names
    quiet_mode: str = QUIET_NORMAL
    quiet_start: str | None = None
    quiet_end: str | None = None

    @property
    def switch_key(self) -> str:
        return f"person:{self.subentry_id}"


@dataclass
class AnimalConfig:
    subentry_id: str
    name: str
    slug: str
    species: str
    description: str
    tips: str
    pattern: str
    base: str
    priority: bool
    always_strict: bool
    added: datetime | None
    known_last_seen: datetime | None = None
    known_location: str | None = None
    appearance: dict[str, Any] | None = None
    sprite: str | None = None
    alert_at: frozenset[str] | str = logic.EVERY
    critical_at: frozenset[str] | str = frozenset()

    @property
    def key(self) -> str:
        return self.name.lower()

    @property
    def switch_key(self) -> str:
        return f"animal:{self.slug}"

    @property
    def rule(self) -> logic.AnimalRule:
        return logic.AnimalRule(
            self.name,
            priority=self.priority,
            always_strict=self.always_strict,
            pattern=self.pattern,
            base=self.base,
        )


@dataclass
class Check:
    """One finished identification, ready to be recorded."""

    camera: CameraConfig
    verdict: logic.Verdict
    models: str
    frame: bytes | None
    at: datetime
    detector: dict[str, Any] | None = None
    counted: bool = False  # set when recorded


# One alert for one person: (person, alert, image url, phone buttons).
type Send = tuple[RecipientConfig, logic.Alert, str, list[dict[str, str]]]


@dataclass
class Frame:
    content: bytes
    at: datetime


def _iso(t: datetime | None) -> str | None:
    return t.isoformat() if t else None


# What an answer changes on a sighting (and what undoing it puts back).
_ANSWER_KEYS = ("animal", "label", "user", "counted", "wrong", "confidence", "log", "empty_reason")


def _row_time(row: dict[str, Any]) -> str:
    """A sighting's sort key: its UTC ISO time ("" sorts a row without one first)."""
    return row.get("time") or ""


def _dt(value: Any) -> datetime | None:
    if not value:
        return None
    parsed = dt_util.parse_datetime(str(value))
    if parsed and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.UTC)
    return parsed


def _local_dt(value: Any) -> datetime | None:
    """A date-time picker value (local, no zone) or an ISO string, as UTC."""
    if not value:
        return None
    parsed = dt_util.parse_datetime(str(value))
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.get_default_time_zone())
    return dt_util.as_utc(parsed)


def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(content)
    tmp.replace(path)


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def _image_width(content: bytes) -> int:
    from io import BytesIO

    from PIL import Image

    try:
        with Image.open(BytesIO(content)) as img:
            return img.width
    except Exception:  # noqa: BLE001
        return 0


async def async_snapshot(hass: HomeAssistant, entity_id: str) -> bytes:
    """A camera's snapshot at full resolution.

    Some cameras hand Home Assistant a small snapshot (older UniFi Protect cameras give
    640x360) although their stream is 2K or 4K. When the snapshot is well below the
    stream's size, one frame is taken from the stream instead (about 3 MP at most); if that
    fails, the snapshot is used as it is. Whether a camera's snapshot is small is measured
    once an hour, not on every check.
    """
    image = await camera_component.async_get_image(hass, entity_id, timeout=SNAPSHOT_TIMEOUT)
    state = hass.states.get(entity_id)
    want = (state.attributes.get("width") if state else None) or 0
    if not isinstance(want, int) or want <= 0 or "ffmpeg" not in hass.config.components:
        return image.content
    known: dict[str, tuple[bool, float]] = hass.data.setdefault(_SNAPSHOT_SMALL, {})
    small, measured = known.get(entity_id, (False, 0.0))
    if not measured or time.monotonic() - measured > SNAPSHOT_RECHECK_SECONDS:
        small = await hass.async_add_executor_job(_image_width, image.content) < want * 0.6
        known[entity_id] = (small, time.monotonic())
    if not small:
        return image.content
    size: dict[str, int] = {}
    high = state.attributes.get("height") if state else None
    if isinstance(high, int) and high > 0 and want * high > STREAM_FRAME_PIXELS:
        # ffmpeg's -s needs both sides: keep the stream's shape (even sizes for the encoder).
        k = (STREAM_FRAME_PIXELS / (want * high)) ** 0.5
        size = {"width": round(want * k / 2) * 2, "height": round(high * k / 2) * 2}
    try:
        from homeassistant.components.ffmpeg import async_get_image as ffmpeg_image

        source = await camera_component.async_get_stream_source(hass, entity_id)
        if source:
            async with asyncio.timeout(SNAPSHOT_TIMEOUT):
                frame = await ffmpeg_image(hass, source, **size)
            if frame:
                return frame
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("%s: stream frame failed, using the snapshot: %s", entity_id, err)
    return image.content


def _write_frames(frame: Path, notification: Path, content: bytes) -> OSError | None:
    """The frame the AI reads (must be written) and the notification copy (best-effort:
    its error is returned)."""
    _write(frame, content)
    try:
        _write(notification, content)
    except OSError as err:
        return err
    return None


def _already_noted(note: str, existing: str | None) -> bool:
    """A note the AI is already given (a repeated tap of an alert's button) isn't added again."""
    return note.casefold() in (existing or "").casefold()


def _rotate_and_write(path: Path, content: bytes) -> None:
    """Keep the previous photo so a wrong identification can be undone."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.replace(path.with_name(path.stem + ".prev" + path.suffix))
    _write(path, content)


def _restore_previous(path: Path) -> bool:
    prev = path.with_name(path.stem + ".prev" + path.suffix)
    if prev.exists():
        prev.replace(path)
        return True
    path.unlink(missing_ok=True)
    return False


class WatchEngine:
    """Owns the config, the persistent state and the pipeline for one entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.signal = f"{DOMAIN}_{entry.entry_id}_updated"
        self.scan_signal = f"{DOMAIN}_{entry.entry_id}_scan"  # scan progress (every 5 s)
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )
        self.data: dict[str, Any] = {}
        self.options: dict[str, Any] = {**DEFAULT_OPTIONS, **entry.options}
        self.cameras: dict[str, CameraConfig] = {}
        self.animals: dict[str, AnimalConfig] = {}  # by slug
        self.recipients: list[RecipientConfig] = []
        self._deterring: dict[str, Callable[[], None]] = {}
        self._unsaved: list[tuple[str, str, bytes, dict[str, Any], bool]] = []  # photos waiting for the folder
        self._flushing = False
        self._pulling = False  # fetching boxes and names from the detector's Photos tool
        self._rev = 0  # goes up with every change that is saved
        self._summaries: dict[str, tuple[tuple[int, int], Any]] = {}
        self._stopped = False
        self.frames: dict[str, Frame] = {}
        self._queued: set[str] = set()
        self.hub_device_id: str | None = None
        self._lock = asyncio.Lock()  # the recording: one check at a time (the AI runs in parallel)
        self._resting: dict[str, datetime] = {}  # model -> until when it's skipped
        self._camera_locks: dict[str, asyncio.Lock] = {}  # snapshot and detector, per camera
        self._photo_locks: dict[str, asyncio.Lock] = {}  # an animal's photo and its .prev, per animal
        self.own_updates = 0  # entry updates made by add_note, which must not reload
        self._unsubs: list[Callable[[], None]] = []
        self._trigger_map: dict[str, list[str]] = {}
        self.references: dict[str, datetime] = {}
        self._load_config()

        self._media_key, self._media_root = media_root(hass)
        self._photo_root = Path(hass.config.path(PHOTO_DIR))
        self._www_root = Path(hass.config.path("www", WWW_SUBDIR))

    # --- config ------------------------------------------------------------------

    def _load_config(self) -> None:
        for cid, d in (self.options.get(CONF_CAMERAS) or {}).items():
            slug = d.get(CONF_SLUG) or slugify(d[CONF_NAME])
            self.cameras[slug] = CameraConfig(
                subentry_id=cid,
                name=d[CONF_NAME],
                slug=slug,
                camera=d[CONF_CAMERA],
                triggers=list(d.get(CONF_TRIGGERS) or []),
                skip_when=list(d.get(CONF_SKIP_WHEN) or []),
                cooldown=logic.Cooldown(
                    minutes=float(d.get(CONF_COOLDOWN, 3)),
                    after_priority_minutes=float(d.get(CONF_PRIORITY_COOLDOWN, 0)),
                    missing_mode_minutes=float(d.get(CONF_MISSING_COOLDOWN, 0)),
                ),
                reopened_by=list(d.get(CONF_REOPENED_BY) or []),
                critical_except=frozenset(n.lower() for n in d.get(CONF_CRITICAL_EXCEPT) or []),
                interval=float(d.get(CONF_INTERVAL) or 0),
                ai_notes=(d.get(CONF_AI_NOTES) or "").strip(),
                deter_lights=list(d.get(CONF_DETER_LIGHTS) or []),
                deter_minutes=float(d.get(CONF_DETER_MINUTES, 2)),
                deter_sound=d.get(CONF_DETER_SOUND) or None,
            )
        for pid, d in (self.options.get(CONF_PEOPLE) or {}).items():
            self.recipients.append(
                RecipientConfig(
                    subentry_id=pid,
                    name=d[CONF_NAME],
                    person=d.get(CONF_PERSON) or None,
                    notify=d[CONF_NOTIFY],
                    quiet_zones=list(d.get(CONF_QUIET_ZONES) or []),
                    missing_alerts=bool(d.get(CONF_MISSING_ALERTS)),
                    sound=d.get(CONF_CRITICAL_SOUND) or "default",
                    volume=float(d.get(CONF_CRITICAL_VOLUME, 0.7)),
                    muted=frozenset(n.lower() for n in d.get(CONF_MUTED) or []),
                    quiet_mode=d.get(CONF_QUIET_MODE) or QUIET_NORMAL,
                    quiet_start=d.get(CONF_QUIET_START) or None,
                    quiet_end=d.get(CONF_QUIET_END) or None,
                )
            )
        for subentry in self.entry.subentries.values():
            if subentry.subentry_type != SUBENTRY_ANIMAL:
                continue
            d = subentry.data
            name = d.get(CONF_NAME) or subentry.title
            slug = d.get(CONF_SLUG) or slugify(name)
            self.animals[slug] = AnimalConfig(
                subentry_id=subentry.subentry_id,
                name=name,
                slug=slug,
                species=d.get(CONF_SPECIES, "cat"),
                description=d.get(CONF_DESCRIPTION, ""),
                tips=d.get(CONF_TIPS, ""),
                pattern=d.get(CONF_PATTERN, "na"),
                base=d.get(CONF_BASE, "na"),
                priority=bool(d.get(CONF_PRIORITY)),
                always_strict=bool(d.get(CONF_ALWAYS_STRICT)),
                added=_dt(d.get(CONF_ADDED)),
                known_last_seen=_local_dt(d.get(CONF_KNOWN_LAST_SEEN)),
                known_location=d.get(CONF_KNOWN_LOCATION),
                appearance=_appearance(d.get(CONF_APPEARANCE)),
                sprite=d.get(CONF_SPRITE) or None,
                alert_at=logic.cameras(d.get(CONF_ALERT_AT, [logic.EVERY])),
                critical_at=logic.cameras(d.get(CONF_CRITICAL_AT, [])),
            )
        self._animal_keys = frozenset(a.key for a in self.animals.values())

    @property
    def rules(self) -> dict[str, logic.AnimalRule]:
        return {a.key: a.rule for a in self.animals.values()}

    def animal_by_name(self, name: str) -> AnimalConfig | None:
        key = name.strip().lower()
        return next((a for a in self.animals.values() if a.key == key or a.slug == key), None)

    @property
    def wildlife(self) -> list[str]:
        names: dict[str, str] = {}
        for w in [*(self.options.get(CONF_PESTS) or []), *(self.options.get(CONF_WILDLIFE) or list(logic.DEFAULT_WILDLIFE))]:
            names.setdefault(w.lower(), w)
        return list(names.values())

    @property
    def pests(self) -> frozenset[str]:
        """Lower-case wildlife kinds on the pest list."""
        return frozenset(p.lower() for p in self.options.get(CONF_PESTS) or [])

    def is_wildlife(self, name: str) -> bool:
        """Any animal that isn't one of yours."""
        return name != logic.NOTHING and logic.is_wildlife(name, self._animal_keys)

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

    def critical_on(self, key: str) -> bool:
        """A Critical alerts switch (camera, animal, wildlife or catch-all). All start off."""
        return bool(self.data.setdefault("critical", {}).get(key))

    async def async_set_critical(self, key: str, on: bool) -> None:
        self.data.setdefault("critical", {})[key] = on
        self._save()
        self._notify()

    def person_critical_on(self, person: RecipientConfig) -> bool:
        """A person's "gets critical alerts" switch; starts on."""
        return bool(self.data.setdefault("critical", {}).get(person.switch_key, True))

    def alerts_on(self, key: str) -> bool:
        """An animal's Alerts switch: off pauses its alerts without losing its cameras."""
        return bool(self.data.setdefault("alerts", {}).get(key, True))

    async def async_set_alerts(self, key: str, on: bool) -> None:
        self.data.setdefault("alerts", {})[key] = on
        self._save()
        self._notify()

    def camera_by_ref(self, ref: str) -> CameraConfig | None:
        ref = ref.strip()
        for cam in self.cameras.values():
            if ref in (cam.slug, cam.camera, cam.name) or ref.lower() == cam.name.lower():
                return cam
        return None

    # --- paths ----------------------------------------------------------------------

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

    # --- state helpers ----------------------------------------------------------------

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
                    if response.status != 200:
                        return
                    body = await response.json()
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
        except (TimeoutError, aiohttp.ClientError, ValueError):
            return  # the detector is away: its inbox keeps everything for the next check
        finally:
            self._pulling = False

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
        if item.get("clear_box") or item.get("box"):
            box = None if item.get("clear_box") else item.get("box")
            if row is not None and row.get("day"):
                await self.async_mark(sid, box)
            else:
                async with self._lock:
                    if not await self.hass.async_add_executor_job(dataset.set_box, self.dataset_root, day, sid, box):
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
            if True:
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

    def animal_state(self, animal: AnimalConfig) -> dict[str, Any]:
        return self.data.setdefault("animals", {}).setdefault(animal.slug, {})

    def camera_state(self, slug: str) -> dict[str, Any]:
        return self.data.setdefault("cameras", {}).setdefault(slug, {})

    def missing_mode(self, animal: AnimalConfig) -> bool:
        return bool(self.data.setdefault("missing", {}).get(animal.slug))

    def any_missing_mode(self) -> bool:
        return any(self.missing_mode(a) for a in self.animals.values())

    async def async_set_missing_mode(self, animal: AnimalConfig, on: bool) -> None:
        self.data.setdefault("missing", {})[animal.slug] = on
        self._save()
        self._notify()

    def last_seen(self, animal: AnimalConfig) -> datetime | None:
        return _dt(self.animal_state(animal).get("last_seen"))

    def photo_sighting(self, animal: AnimalConfig) -> str | None:
        """The id of the sighting the animal's photo came from (the card shows its crop)."""
        at = self.animal_state(animal).get("photo_at")
        if not at:
            return None
        rows = self.sightings()
        i = bisect_left(rows, at, key=_row_time)  # each check has its own snapshot time
        return rows[i].get("id") if i < len(rows) and rows[i].get("time") == at else None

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

    def photo_version(self, row: dict[str, Any] | None) -> int | None:
        """Changes when the box drawn on a sighting's photo does, so its crop is loaded anew."""
        if not row:
            return None
        return row.get("box_at") or (1 if row.get("box") else None)

    def is_absent(self, animal: AnimalConfig, now: datetime | None = None) -> bool:
        if animal.priority:
            return False
        return logic.recently_absent(
            self.last_seen(animal),
            now or dt_util.utcnow(),
            float(self.options.get(CONF_ABSENT_DAYS, 14)),
        )

    def strict_keys(self, now: datetime | None = None) -> set[str]:
        return {
            a.key
            for a in self.animals.values()
            if not a.priority and (a.always_strict or self.is_absent(a, now))
        }

    def until_active(self, value: Any, now: datetime | None = None) -> bool:
        until = _dt(value)
        return bool(until and until > (now or dt_util.utcnow()))

    def sightings(self) -> list[dict[str, Any]]:
        return self.data.setdefault("sightings", [])

    def counted_sightings(
        self, animal: AnimalConfig, since: datetime | None = None
    ) -> list[dict]:
        rows = self.sightings()
        if since is not None:  # time-ordered UTC ISO rows: skip straight past the old ones
            rows = rows[bisect_right(rows, _iso(dt_util.as_utc(since)) or "", key=_row_time):]
        return [
            s
            for s in rows
            if s.get("animal") == animal.name and s.get("counted") and not s.get("wrong")
        ]

    def night_start(self) -> datetime | None:
        return _dt(self.data.get("last_summary_at"))

    # --- lifecycle ----------------------------------------------------------------------

    async def async_start(self) -> None:
        self.data = await self._store.async_load() or {}
        self.data.setdefault("animals", {})
        self.data.setdefault("cameras", {})
        self.data.setdefault("sightings", [])
        self.data.setdefault("missing", {})
        self.data.setdefault("ai", {"day": None, "models": {}})
        for old in ("comparisons", "species"):  # before 0.12: shadow mode and wildlife pages
            self.data.pop(old, None)
        self.data.setdefault("critical", {})
        self.data.setdefault("alerts", {})
        self._prune_removed()
        for record in (self.data.get("scans") or {}).values():
            if record.get("state") == "scanning":  # a restart ended the watch on it
                record.update(state="error", error="Interrupted by a restart.")
        for row in self.sightings():
            row.setdefault("id", uuid4().hex[:10])
        self.sightings().sort(key=lambda s: s.get("time") or "")  # older versions appended
        await self._follow_renames()
        # In the background: the saved photos may be on a slow or sleeping disk.
        self.entry.async_create_background_task(self.hass, self._fill_missing_photos(), f"{DOMAIN} photos")
        if "www_secret" not in self.data:
            self.data["www_secret"] = token_hex(16)
            self._save()
        # Lights a deterrent left on when Home Assistant stopped: their timer is gone.
        if leftover := self._deterrent_lights():
            self._unsubs.append(async_at_started(self.hass, partial(self._lights_off, leftover)))
        await self.hass.async_add_executor_job(self._load_frames)
        # A last-seen entered in setup (e.g. carried over from another system) is the
        # starting point until a newer sighting replaces it.
        for animal in self.animals.values():
            known = animal.known_last_seen
            current = self.last_seen(animal)
            if known and (current is None or known > current):
                state = self.animal_state(animal)
                state["last_seen"] = _iso(known)
                state["location"] = animal.known_location or state.get("location")

        if not self.options.get(CONF_FIRST_LOOK):
            _LOGGER.warning("No AI model is set for the first look; checks will find nothing")

        trigger_map: dict[str, list[str]] = {}
        for cam in self.cameras.values():
            for entity_id in cam.triggers:
                trigger_map.setdefault(entity_id, []).append(cam.slug)
        self._trigger_map = trigger_map
        if trigger_map:
            self._unsubs.append(
                async_track_state_change_event(self.hass, list(trigger_map), self._on_trigger)
            )
        # Cameras without (or besides) a motion sensor: a check every N minutes.
        for cam in self.cameras.values():
            if cam.interval > 0:
                self._unsubs.append(
                    async_track_time_interval(
                        self.hass,
                        partial(self._on_interval, cam.slug),
                        timedelta(minutes=cam.interval),
                    )
                )
        self._unsubs.append(self.hass.bus.async_listen(EVENT_ACTION, self._on_phone_action))
        summary = dt_util.parse_time(self.options.get(CONF_SUMMARY_TIME, "08:05:00"))
        self._unsubs.append(
            async_track_time_change(
                self.hass,
                self._on_summary_time,
                hour=summary.hour,
                minute=summary.minute,
                second=summary.second,
            )
        )
        self._unsubs.append(async_track_time_interval(self.hass, self._on_tick, TICK))

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        # A reload must not leave the deterrent lights on: their timers go with it.
        await self._lights_off(self._deterrent_lights())
        for cancel in self._deterring.values():
            cancel()
        self._deterring.clear()
        self._stopped = True
        await self._store.async_save(self.data)

    def _prune_removed(self) -> None:
        """Forget the state of cameras, animals and people that were removed."""
        switches = {
            *(c.switch_key for c in self.cameras.values()),
            *(a.switch_key for a in self.animals.values()),
            *(p.switch_key for p in self.recipients),
            *(builtin_switch_key(k) for k in BUILTIN_KEYS.values()),
        }
        for key, keep in (
            ("cameras", self.cameras),
            ("animals", self.animals),
            ("missing", self.animals),
            ("critical", switches),
            ("alerts", switches),
        ):
            stored = self.data[key]
            for gone in [k for k in stored if k not in keep]:
                del stored[gone]

    def _deterrent_lights(self) -> list[str]:
        """Every light a deterrent turned on and still owes turning off; forgets them."""
        lights = [e for turned_on in self.data.pop("deterring", {}).values() for e in turned_on]
        if lights:
            self._save()
        return lights

    async def _lights_off(self, entity_ids: list[str], _hass: HomeAssistant | None = None) -> None:
        if not entity_ids:
            return
        try:
            await self.hass.services.async_call(
                "homeassistant", "turn_off", {"entity_id": entity_ids}, blocking=False
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Deterrent lights not turned off: %s", err)

    def _load_frames(self) -> None:
        self._scan_references()
        # Notification pictures from before the secret folder were guessable, and any
        # other folder (an old secret's) still answers its links: they all go.
        try:
            olds = list(self._www_root.iterdir())
        except OSError as err:
            olds = []
            _LOGGER.debug("Old notification pictures not listed: %s", err)
        for old in olds:  # one that can't go doesn't keep the rest
            try:
                if old.is_symlink() or old.is_junction():
                    continue  # never follow a link out of the folder
                if old.is_dir():
                    if old.name != self._www_secret:
                        shutil.rmtree(old)
                elif old.suffix == ".jpg":
                    old.unlink(missing_ok=True)
            except OSError as err:
                _LOGGER.debug("Old notification picture %s not removed: %s", old.name, err)
        for slug in self.cameras:
            path = self.frame_path(slug)
            content = _read(path)
            if content:
                at = datetime.fromtimestamp(path.stat().st_mtime, dt_util.UTC)
                self.frames[slug] = Frame(content, at)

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

    def _save(self) -> None:
        self._rev += 1
        if self._stopped:  # a check that outlived a reload must not write over the new engine's data
            return
        self._store.async_delay_save(lambda: self.data, 5)

    def _summary(self, key: str, compute: Callable[[], Any]) -> Any:
        """A summary of the sightings (asked for on every update by the sensors), worked out
        again only after something was saved or five minutes passed (its time windows move)."""
        stamp = (self._rev, int(time.time() // 300))
        hit = self._summaries.get(key)
        if hit is None or hit[0] != stamp:
            hit = self._summaries[key] = (stamp, compute())
        return hit[1]

    @callback
    def _notify(self) -> None:
        async_dispatcher_send(self.hass, self.signal)

    # --- triggers -------------------------------------------------------------------------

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

    # --- one check ----------------------------------------------------------------------------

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

            detector = await self._detect(content)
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
                verdict, models = await self._name(cam, detector)
            if detector is not None:
                self._log_local(detector, verdict, used=models.startswith("Local model"), now=now)
            check = Check(cam, verdict, models, content, now, detector=detector)
            async with self._lock:
                sends = await self._record(check)
        # Phones are told after the locks are released: a slow notify service must not
        # hold up the next check.
        await self._deliver(sends)
        return self._result(check)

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
        if verdict.animal == logic.NO_ANSWER and naming != LOCAL_OFF:
            fill = self._local_verdict(detector, sure_only=False)
            if fill is not None:
                return fill, f"{label}, no AI answered"
        return verdict, models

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
                    model=info.get("model"),
                )
        except Exception as err:  # noqa: BLE001 - a bad reply counts as no answer
            _LOGGER.info("Local detector gave no answer: %s", err)
            stats["last_error"] = str(err)[:200] or type(err).__name__
            return None
        stats.pop("last_error", None)
        return result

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

    def _local_verdict(self, det: dict[str, Any] | None, *, sure_only: bool) -> logic.Verdict | None:
        """The trained model's answer as a verdict. sure_only: only a name it has proved it
        gets right (at or above that name's line) and that needs no double-check: never a
        priority, always-strict, long-absent or missing animal. Otherwise any name it gave
        (for when no AI answered), sure or not."""
        if not det or not det.get("name"):
            return None
        name = str(det["name"])
        conf = float(det.get("name_confidence") or 0.0)
        if name.lower() == "animal" or det["animal"] < float(self.options.get(CONF_DETECTOR_MIN, 0.2)):
            return None
        line = det.get("sure_from")
        sure = line is not None and conf >= float(line)
        animal = self.animal_by_name(name)
        if sure_only:
            if not sure:
                return None
            if animal and (animal.priority or animal.always_strict or self.missing_mode(animal)):
                return None
            if name.lower() in self.strict_keys():
                return None
        display = animal.name if animal else name
        level = logic.HIGH if sure else logic.MEDIUM if conf >= 0.5 else logic.LOW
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
                "sure": det.get("sure_from") is not None
                and float(det.get("name_confidence") or 0.0) >= float(det["sure_from"]),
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

    # --- the AI chain ---------------------------------------------------------------------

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
            for pos, (index, model) in enumerate(models):
                raw = await self._ask(model, prompt, attachments, last=pos == len(models) - 1)
                if raw.strip():
                    first, first_model, first_label = logic.tidy(raw), model, self._model_label(model, index)
                    from_backup = index > 0
                    said.update(first=first, first_label=first_label, first_box=logic.parse_box(raw))
                    return True
            return False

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
            awake = set(self._awake([m for m in chain if m != first_model]))
            # A model never second-guesses itself; resting models are skipped.
            order = [(i, m) for i, m in enumerate(chain) if m in awake]
            for pos, (index, model) in enumerate(order):
                if index and first_model is None:
                    break  # nobody answered the first look: only the main second model tries
                raw = await self._ask(model, prompt, attachments, last=pos == len(order) - 1)
                if raw.strip():
                    second, second_label = logic.tidy(raw), self._model_label(model, index)
                    said.update(second=second, second_label=second_label, second_box=logic.parse_box(raw))
                    break
        # A priority animal that no second model could check (all down, out of free
        # uses, no internet) still alerts, but isn't counted until someone confirms it.
        said["unchecked"] = bool(answer and answer.name in priority and not second)

        return self._decide(said)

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
        now = dt_util.utcnow()
        awake = [m for m in models if self._resting.get(m, now) <= now]
        return awake or models

    async def _ask(
        self, model: str, prompt: str, attachments: list[dict[str, str]], last: bool = False
    ) -> str:
        answer = await self._ask_once(model, prompt, attachments)
        if answer is None and last:  # busy, and no other model left: one quick retry
            await asyncio.sleep(BUSY_RETRY_SECONDS)
            answer = await self._ask_once(model, prompt, attachments)
        return answer or ""

    async def _ask_once(
        self, model: str, prompt: str, attachments: list[dict[str, str]]
    ) -> str | None:
        """The model's text; "" for no answer; None when it was only busy."""
        stats = self._ai_stats(model)
        stats["calls"] += 1
        try:
            async with asyncio.timeout(AI_TIMEOUT):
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
            if isinstance(err, TimeoutError) or _is_busy(err):
                self._resting[model] = dt_util.utcnow() + MODEL_REST
                stats["resting_until"] = _iso(self._resting[model])
                return None
            return ""
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, str):
            stats["errors"] += 1
            stats["last_error"] = "No text in the reply"
            stats["last_error_at"] = _iso(dt_util.utcnow())
            return ""
        stats["answers"] += 1
        stats["last_answer_at"] = _iso(dt_util.utcnow())
        return data

    # --- recording -----------------------------------------------------------------------------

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

    # --- timers -------------------------------------------------------------------------------

    @callback
    def _on_tick(self, now: datetime) -> None:
        """Expire 'on camera now', current animals and the confirmed signal."""
        changed = False
        for state in self.data.get("cameras", {}).values():
            if state.get("current") and not self.until_active(state.get("current_until"), now):
                state["current"] = None
                changed = True
        for state in self.data.get("animals", {}).values():
            for key in ("on_camera_until", "confirmed_until"):
                if state.get(key) and not self.until_active(state.get(key), now):
                    state[key] = None
                    changed = True
        if changed:
            self._save()
        if self._unsaved:
            self.entry.async_create_background_task(self.hass, self._flush_unsaved(), f"{DOMAIN} unsaved photos")
        if self._detector_url() and not self._pulling:
            self.entry.async_create_background_task(self.hass, self._pull_marks(), f"{DOMAIN} detector marks")
        # Absent status and "tonight" can change with the clock alone.
        if changed or now.second < TICK.seconds:
            self._notify()

    @callback
    def _on_summary_time(self, now: datetime) -> None:
        self.build_summary(now)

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

    async def _prune_dataset(self, limit: int) -> None:
        try:
            await self.hass.async_add_executor_job(dataset.prune, self.dataset_root, limit)
        except OSError as err:  # training data is best-effort
            _LOGGER.debug("Training data not pruned: %s", err)

    # --- services ---------------------------------------------------------------------------------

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

    def _detector_disagrees(self, check: Check) -> bool:
        """An AI looked and was sure nothing is there, but the local detector saw an animal."""
        det, v = check.detector, check.verdict
        if not det or check.models.startswith("Local") or v.animal != logic.NOTHING or v.confidence != logic.HIGH:
            return False
        return float(det.get("animal") or 0.0) >= max(DISAGREE_MIN, float(self.options.get(CONF_DETECTOR_MIN, 0.2)))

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

    async def async_mark(self, sid: str, box: list[float] | None) -> dict[str, Any]:
        """Where the animal is in a sighting's saved photo, marked by a person (0-1: x1, y1,
        x2, y2; None takes the mark away). The detector's training uses it before any other
        box, and the zoomed-in photo is cut around it."""
        row = self.find_sighting(sid, None)
        if row is None or not row.get("day"):
            return {"marked": None}
        if box is not None:
            x1, y1, x2, y2 = (min(1.0, max(0.0, float(v))) for v in box)
            box = [min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)]
            if box[2] - box[0] < 0.005 or box[3] - box[1] < 0.005:
                return {"marked": None}
        async with self._lock:  # one rewrite of the photo's record at a time (an answer may follow at once)
            saved = await self.hass.async_add_executor_job(dataset.set_box, self.dataset_root, row["day"], row["id"], box)
        if not saved:
            return {"marked": None}
        row["box"] = bool(box)
        row["box_at"] = int(time.time() * 1000)  # a new picture address: browsers keep the old one
        self._save()
        self._notify()
        return {"marked": row["id"], "box": box}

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
        """Right / Not sure / It was… (typed) buttons on an alert."""
        parts = str(event.data.get("action", "")).split("|")
        if len(parts) < 3 or parts[0] != ACTION_PREFIX:
            return
        verb, sid = parts[1], parts[2]
        if verb == "was":
            typed = str(event.data.get("reply_text") or "").strip()
            if not typed:
                return
            target = self.animal_by_name(typed)
            wild = next((w for w in self.wildlife if w.lower() == typed.lower()), None)
            answer = target.name if target else wild or typed
        elif verb == "is" and len(parts) > 3:  # alerts sent before the typed reply existed
            target = self.animal_by_name(parts[3])
            answer = target.name if target else parts[3]
        elif verb in ("right", "wrong", "unsure", "other"):
            answer = verb
        else:
            return
        self.entry.async_create_task(self.hass, self.async_correct(sid, None, answer), f"{DOMAIN} correct {sid}")

    # --- alerts and deterrents ------------------------------------------------------------------

    def camera_rule(self, cam: CameraConfig) -> logic.CameraRule:
        return logic.CameraRule(
            cam.slug, cam.name, self.critical_on(cam.switch_key), cam.critical_except
        )

    def alert_rules(self) -> dict[str, logic.AlertRule]:
        """Each named animal, with its switches applied."""
        floor = self.options.get(CONF_MIN_CONFIDENCE, logic.MEDIUM)
        rules: dict[str, logic.AlertRule] = {}
        for a in self.animals.values():
            rules[a.key] = logic.AlertRule(
                a.name,
                alert_at=a.alert_at,
                min_confidence=floor,
                critical_at=a.critical_at or a.alert_at,
                alerts_on=self.alerts_on(a.switch_key),
                critical_on=self.critical_on(a.switch_key),
                priority=a.priority,
            )
        return rules

    def builtin_rules(self) -> dict[str, logic.AlertRule]:
        floor = self.options.get(CONF_MIN_CONFIDENCE, logic.MEDIUM)
        rules = {}
        for name, key in BUILTIN_KEYS.items():
            alert_at = logic.cameras(self.options.get(f"{key}_{CONF_ALERT_AT}", []))
            rules[name] = logic.AlertRule(
                name,
                alert_at=alert_at,
                min_confidence=floor,
                critical_at=logic.cameras(self.options.get(f"{key}_{CONF_CRITICAL_AT}", [])) or alert_at,
                critical_on=self.critical_on(builtin_switch_key(key)),
                repeat_every=name == logic.BUILTIN_PEST,  # scared off and back: tell again
            )
        return rules

    def _repeat(
        self,
        cam: CameraConfig,
        v: logic.Verdict,
        now: datetime,
        rules: dict[str, logic.AlertRule],
        builtins: dict[str, logic.AlertRule],
    ) -> tuple[bool, str | None]:
        """Is this the same visit as the subject's last sighting at this camera?"""
        rule = logic.subject_of(v, rules, builtins, self.pests)
        if rule is None:
            return False, None
        visits = self.camera_state(cam.slug).setdefault("visits", {})
        gap = logic.cooldown_window(cam.cooldown, rule.priority, False).total_seconds() / 60
        same = logic.same_visit(_dt(visits.get(rule.key)), now, gap, VISIT_SLACK_MINUTES)
        return same, rule.key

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
        rules, builtins = self.alert_rules(), self.builtin_rules()
        repeat, visit_key = (False, None) if test else self._repeat(cam, v, now, rules, builtins)
        alerts = logic.plan_alerts(
            v,
            self.camera_rule(cam),
            rules,
            builtins,
            missing,
            logic.clock(dt_util.as_local(now)),
            test=test,
            repeat=repeat,
            pests=self.pests,
            deterred=deterred,
        )
        if visit_key and any(a.kind != "missing" for a in alerts):
            self.camera_state(cam.slug).setdefault("visits", {})[visit_key] = _iso(now)
            self._save()
        if not alerts:
            return []
        image = self.image_url(cam.slug, now)
        actions = []
        if sid and self.options.get(CONF_BUTTONS, True):
            actions = [
                {"action": f"{ACTION_PREFIX}|right|{sid}", "title": "✓ Right"},
                {"action": f"{ACTION_PREFIX}|unsure|{sid}", "title": "? Not sure"},
                # "Other": it was something else. Works on a watch (no typing, no page): the
                # sighting leaves that animal's tracking and waits in To review for the pick.
                {"action": f"{ACTION_PREFIX}|other|{sid}", "title": "… Other"},
            ]
        sends: list[Send] = []
        for alert in alerts:
            for person in self.recipients:
                if alert.audience == logic.AUDIENCE_MISSING and not person.missing_alerts:
                    continue
                if alert.audience == logic.AUDIENCE_NOT_MISSING and person.missing_alerts:
                    continue
                if alert.kind != "missing" and {alert.subject.lower(), v.animal.lower()} & person.muted:
                    continue
                sends.append((person, alert, image, actions))
        return sends

    async def _deliver(self, sends: list[Send]) -> None:
        """In order (a missing-mode alert first); one phone failing never stops the others."""
        for send in sends:
            await self._send(*send)

    def _quiet(self, person: RecipientConfig) -> bool:
        """In one of the person's quiet zones (work) or inside their quiet hours."""
        if person.quiet_start and person.quiet_end:
            start = dt_util.parse_time(person.quiet_start)
            end = dt_util.parse_time(person.quiet_end)
            if start and end and start != end and logic.in_time_window(dt_util.now().time(), start, end):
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
            data: dict[str, Any] = {"image": image, "tag": alert.tag, "push": push}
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

    # --- bulk scanning ----------------------------------------------------------------------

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

    def test_event(self, cam: CameraConfig, animal: str, confidence: str, candidate: str) -> dict[str, Any]:
        now = dt_util.utcnow()
        rule = self.rules.get(animal.lower())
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


def _appearance(value: Any) -> dict[str, Any] | None:
    """A stored card look; anything that isn't settings (text typed into an old form) is none."""
    return dict(value) if isinstance(value, Mapping) and value else None


def builtin_switch_key(key: str) -> str:
    return f"builtin:{key}"


def media_root(hass: HomeAssistant) -> tuple[str, Path]:
    """The media folder the AI reads attachments from, and our folder inside it."""
    media_dirs = hass.config.media_dirs or {"local": hass.config.path("media")}
    key = "local" if "local" in media_dirs else next(iter(media_dirs))
    return key, Path(media_dirs[key]) / MEDIA_SUBDIR


def reference_file(hass: HomeAssistant, animal_slug: str) -> Path:
    return media_root(hass)[1] / "reference" / f"{animal_slug}.jpg"


def save_reference(source: Path | bytes, target: Path, max_side: int = 1280) -> None:
    """Store a reference photo as a JPEG no larger than `max_side` (fewer AI tokens)."""
    from io import BytesIO  # noqa: PLC0415

    from PIL import Image  # noqa: PLC0415

    try:  # iPhone photos (HEIC/HEIF)
        from pillow_heif import register_heif_opener  # noqa: PLC0415

        register_heif_opener()
    except ImportError:
        pass
    target.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(BytesIO(source) if isinstance(source, bytes) else source) as original:
        img = original.convert("RGB")
        img.thumbnail((max_side, max_side))
        buffer = BytesIO()
        img.save(buffer, "JPEG", quality=90)
    _write(target, buffer.getvalue())


def remove_file(path: Path) -> None:
    path.unlink(missing_ok=True)
