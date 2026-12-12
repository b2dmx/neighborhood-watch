"""The set-up cameras, animals and people, as the engine uses them."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .. import logic
from ..const import QUIET_NORMAL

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
    quiet_times: tuple[tuple[str, str, tuple[int, ...]], ...] = ()  # each quiet-hours window: start, end, weekdays (none: every day)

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

    @property
    def key(self) -> str:
        return self.name.lower()

    @property
    def switch_key(self) -> str:
        return f"animal:{self.slug}"

    @property
    def named(self) -> logic.Named:
        return logic.Named(self.name, self.priority, self.species, self.slug)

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

def _appearance(value: Any) -> dict[str, Any] | None:
    """A stored card look; anything that isn't settings (text typed into an old form) is none."""
    return dict(value) if isinstance(value, Mapping) and value else None
