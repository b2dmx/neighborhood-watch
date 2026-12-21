"""The watch engine: cameras → snapshot → AI chain → verdict → tracking and the sighting event.

Each camera takes its snapshot, asks the local detector and then the AI as soon as it
triggers, under a lock of its own (so cameras are checked side by side). Only the recording
runs one at a time, answers from To review included, which keeps the order of sightings. A
camera already waiting its turn is not queued twice.
"""
from __future__ import annotations

from collections import OrderedDict
import logging
import asyncio
from bisect import bisect_right
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from secrets import token_hex
import shutil
import time
from typing import Any
from uuid import uuid4

from homeassistant.components import camera as camera_component
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util, slugify

from .. import alertlist, logic
from ..const import (
    CONF_ALERT_LIST,
    CONF_DATASET,
    CONF_CRITICAL_SOUND,
    CONF_CRITICAL_VOLUME,
    CONF_DETER_LIGHTS,
    CONF_DETER_MINUTES,
    CONF_DETER_SOUND,
    CONF_AI_NOTES,
    CONF_INTERVAL,
    CONF_MISSING_ALERTS,
    CONF_MUTED,
    CONF_NOTIFY,
    CONF_PERSON,
    CONF_PESTS,
    CONF_CAMERAS,
    CONF_PEOPLE,
    CONF_QUIET_END,
    CONF_QUIET_MODE,
    CONF_QUIET_START,
    CONF_QUIET_TIMES,
    CONF_QUIET_ZONES,
    EVENT_ACTION,
    EVENT_ALERTS_CHANGED,
    QUIET_NORMAL,
    CONF_ABSENT_DAYS,
    CONF_ADDED,
    CONF_ALWAYS_STRICT,
    CONF_APPEARANCE,
    CONF_SPRITE,
    CONF_BASE,
    CONF_CAMERA,
    CONF_COOLDOWN,
    CONF_DESCRIPTION,
    CONF_FIRST_LOOK,
    CONF_KNOWN_LAST_SEEN,
    CONF_KNOWN_LOCATION,
    CONF_MISSING_COOLDOWN,
    CONF_NAME,
    CONF_PATTERN,
    CONF_PRIORITY,
    CONF_PRIORITY_COOLDOWN,
    CONF_REOPENED_BY,
    CONF_SKIP_WHEN,
    CONF_SLUG,
    CONF_SPECIES,
    CONF_SUMMARY_TIME,
    CONF_TIPS,
    CONF_TRIGGERS,
    CONF_WILDLIFE,
    DEFAULT_OPTIONS,
    DOMAIN,
    PHOTO_DIR,
    STORAGE_VERSION,
    SUBENTRY_ANIMAL,
    WWW_SUBDIR,
)
from .checks import ChecksMixin
from .ai import AiMixin
from .local import LocalMixin
from .review import ReviewMixin
from .alerts import AlertsMixin
from .photos import PhotosMixin
from .history import HistoryMixin
from .outage import PROBE_TICK, OutageMixin
from .scans import ScansMixin
from .files import (
    _dt,
    _iso,
    _local_dt,
    _read,
    _row_time,
    media_root,
    reference_file,
    remove_file,
    save_reference,
)
from .models import (
    AnimalConfig,
    CameraConfig,
    Check,
    Frame,
    RecipientConfig,
    TICK,
    _appearance,
)

_LOGGER = logging.getLogger(__package__)


class WatchEngine(ChecksMixin, AiMixin, LocalMixin, ReviewMixin, AlertsMixin, PhotosMixin, HistoryMixin, ScansMixin, OutageMixin):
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
        self._pictures: OrderedDict[tuple[str, str, str, str], bytes] = OrderedDict()  # card-sized photos
        self._making: dict[tuple[str, str, str, str], asyncio.Future[bytes | None]] = {}  # being made now
        self._warming = False  # making the listed photos' pictures ahead
        self._flushing = False
        self._pulling = False  # fetching boxes and names from the detector's Photos tool
        # Answered photos training can't use until boxed, as the detector last listed them.
        self.need_box: list[dict[str, str]] = []
        self.need_box_total = 0
        self._boxes_done: set[str] = set()  # boxed or skipped here, perhaps still in its list
        self._rev = 0  # goes up with every change that is saved
        self._summaries: dict[str, tuple[tuple[int, int], Any]] = {}
        self._stopped = False
        self.frames: dict[str, Frame] = {}
        self._queued: set[str] = set()
        self.hub_device_id: str | None = None
        self._lock = asyncio.Lock()  # the recording: one check at a time (the AI runs in parallel)
        self._resting: dict[str, datetime] = {}  # model -> until when it's skipped
        self._rest_fails: dict[str, int] = {}  # model -> overloads/timeouts in a row
        self._probing = False  # asking the detector and the NAS AI whether they still answer
        self._probed: dict[str, datetime] = {}  # helper -> when it was last asked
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
                interval=float(d.get(CONF_INTERVAL) or 0),
                ai_notes=(d.get(CONF_AI_NOTES) or "").strip(),
                deter_lights=list(d.get(CONF_DETER_LIGHTS) or []),
                deter_minutes=float(d.get(CONF_DETER_MINUTES, 2)),
                deter_sound=d.get(CONF_DETER_SOUND) or None,
            )
        for pid, d in (self.options.get(CONF_PEOPLE) or {}).items():
            self.recipients.append(self._recipient(pid, d))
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
            )
        self._animal_keys = frozenset(a.key for a in self.animals.values())

    @staticmethod
    def _recipient(pid: str, d: Mapping[str, Any]) -> RecipientConfig:
        # Before 0.44 a person had one quiet-hours window.
        one = [[d.get(CONF_QUIET_START), d.get(CONF_QUIET_END)]]
        times = tuple(
            (str(w[0]), str(w[1]), tuple(w[2]) if len(w) > 2 else ()) for w in d.get(CONF_QUIET_TIMES, one) if w[0] and w[1]
        )
        return RecipientConfig(
            quiet_times=times,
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

    def async_update_person(self, pid: str, changes: Mapping[str, Any]) -> None:
        """A person's alert settings changed on the sidebar page: in effect at once, without
        a reload (their phone is the exception: its switch moves to the new phone's device)."""
        people = dict(self.entry.options.get(CONF_PEOPLE) or {})
        stored = dict(people[pid])
        updated = {**stored, **changes}
        if updated == stored:
            return
        self._alerts_changed()
        people[pid] = updated
        if updated.get(CONF_NOTIFY) == stored.get(CONF_NOTIFY):
            self.own_updates += 1
            self.options[CONF_PEOPLE] = people
            self.recipients = [
                self._recipient(pid, updated) if r.subentry_id == pid else r for r in self.recipients
            ]
        self.hass.config_entries.async_update_entry(self.entry, options={**self.entry.options, CONF_PEOPLE: people})
        self._notify()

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

    @property
    def named(self) -> dict[str, logic.Named]:
        """Your animals by lower-case name, as the alerts see them."""
        return {a.key: a.named for a in self.animals.values()}

    async def async_set_critical(self, key: str, on: bool) -> None:
        self.data.setdefault("critical", {})[key] = on
        self._save()
        self._notify()
        self._alerts_changed()

    def person_critical_on(self, person: RecipientConfig) -> bool:
        """A person's "alerts can ring through silent mode" switch; starts on."""
        return bool(self.data.setdefault("critical", {}).get(person.switch_key, True))

    # --- the alert list ---

    @property
    def alert_list(self) -> list[dict[str, Any]]:
        return list(self.options.get(CONF_ALERT_LIST) or [])

    @property
    def alert_off(self) -> dict[str, list[str]]:
        """Per alert id: the people who switched it off for themselves."""
        return self.data.setdefault("alert_off", {})

    def alert_gets(self, alert: Mapping[str, Any], person: RecipientConfig) -> bool:
        return alertlist.gets(alert, person.subentry_id, self.alert_off)

    def specs_for(self, person: RecipientConfig) -> list[logic.AlertSpec]:
        """The alerts this person gets, of those on at this time of day and week."""
        now = dt_util.now()
        return [
            alertlist.spec(a) for a in self.alert_list if self.alert_gets(a, person) and alertlist.active(a, now)
        ]

    def alert_label(self, alert: Mapping[str, Any]) -> str:
        names = {a.named.token: a.name for a in self.animals.values()} | {w.lower(): w for w in self.wildlife}
        return alertlist.label(alert, names)

    async def async_set_alert(self, alert_id: str, people: Iterable[str], on: bool) -> None:
        """Switch an alert on or off for these people (ids); the others keep theirs."""
        off = set(self.alert_off.get(alert_id) or ())
        off = off - set(people) if on else off | set(people)
        if off:
            self.alert_off[alert_id] = sorted(off)
        else:
            self.alert_off.pop(alert_id, None)
        self._save()
        self._notify()
        self._alerts_changed()

    def _alerts_changed(self) -> None:
        """Every open Alerts tab (the sidebar page, the detector's page) redraws."""
        self.hass.bus.async_fire(EVENT_ALERTS_CHANGED)

    def async_save_options(self, changes: Mapping[str, Any]) -> None:
        """Settings changed from the sidebar page: saved, and the integration reloads."""
        self._alerts_changed()
        self.hass.config_entries.async_update_entry(self.entry, options={**self.entry.options, **changes})

    def _alert_list_from_older_settings(self) -> None:
        """Before 0.43 alerts were set per animal, per catch-all and per camera, with
        switches beside them. Once: the same alerts, as the alert list."""
        if CONF_ALERT_LIST in self.entry.options:
            return
        alerts, off = alertlist.from_legacy(
            self.entry.options,
            [
                {**s.data, CONF_NAME: s.data.get(CONF_NAME) or s.title, CONF_SLUG: s.data.get(CONF_SLUG) or slugify(s.data.get(CONF_NAME) or s.title)}
                for s in self.entry.subentries.values()
                if s.subentry_type == SUBENTRY_ANIMAL
            ],
            self.data.get("alerts") or {},
            self.data.get("critical") or {},
            [p.subentry_id for p in self.recipients],
        )
        self.data["alert_off"] = off
        self.options[CONF_ALERT_LIST] = alerts
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, CONF_ALERT_LIST: alerts}
        )
        self._save()

    def camera_by_ref(self, ref: str) -> CameraConfig | None:
        ref = ref.strip()
        for cam in self.cameras.values():
            if ref in (cam.slug, cam.camera, cam.name) or ref.lower() == cam.name.lower():
                return cam
        return None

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
        self.data.setdefault("alert_off", {})
        self._alert_list_from_older_settings()
        self.data.pop("alerts", None)  # before 0.43: each animal's Alerts switch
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
        self._start_outage_watch()
        self._unsubs.append(async_track_time_interval(self.hass, self._on_probe, PROBE_TICK))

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
        for key, keep in (
            ("cameras", self.cameras),
            ("animals", self.animals),
            ("missing", self.animals),
            ("critical", {p.switch_key for p in self.recipients}),
            ("alert_off", {a["id"] for a in self.alert_list}),
        ):
            stored = self.data[key]
            for gone in [k for k in stored if k not in keep]:
                del stored[gone]
        people = {p.subentry_id for p in self.recipients}
        for alert_id, off in self.alert_off.items():
            self.alert_off[alert_id] = [p for p in off if p in people]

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
        self._keep_detector_awake()
        if not self._warming and self.options.get(CONF_DATASET, True):
            self.entry.async_create_background_task(self.hass, self._warm_lists(), f"{DOMAIN} pictures ahead")
        if self._detector_url() and not self._pulling:
            self.entry.async_create_background_task(self.hass, self._pull_marks(), f"{DOMAIN} detector marks")
        # Absent status and "tonight" can change with the clock alone.
        if changed or now.second < TICK.seconds:
            self._notify()

    @callback
    def _on_summary_time(self, now: datetime) -> None:
        self.build_summary(now)
