"""The alert list: its stored form, its labels, and the move from the older settings
(pure, so it can be tested on its own).

A stored alert:
  {"id", "what": [tokens], "where": ["*"] or [camera slugs], "ring": bool,
   "sure": "low" | "medium" | "high", "every": bool, "except": [lower-case names],
   "only": [person ids]}  # empty: everyone
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any
from uuid import uuid4

from . import logic
from .const import (
    BUILTIN_DEFAULTS,
    CONF_ALERT_AT,
    CONF_CAMERAS,
    CONF_CRITICAL_AT,
    CONF_CRITICAL_EXCEPT,
    CONF_MIN_CONFIDENCE,
    CONF_SLUG,
)

LEVELS = (logic.LOW, logic.MEDIUM, logic.HIGH)
GROUPS = {
    logic.ANYTHING: "Anything at all",
    logic.ANY_PET: "Any pet",
    logic.ANY_WILDLIFE: "Any wildlife",
    **logic.BUILTIN_TOKENS,
}


def new_id() -> str:
    return uuid4().hex[:8]


def clean(raw: Mapping[str, Any], cameras: Iterable[str], people: Iterable[str]) -> dict[str, Any]:
    """An alert as it is stored; ValueError (in plain words) if it can't be one."""
    what = list(dict.fromkeys(str(t).strip().lower() for t in raw.get("what") or [] if str(t).strip()))
    if not what:
        raise ValueError("Pick what the alert is for.")
    if logic.ANYTHING in what:
        what = [logic.ANYTHING]
    known = set(cameras)
    where = [str(c) for c in raw.get("where") or []]
    if logic.EVERY in where:
        where = [logic.EVERY]
    else:
        where = [c for c in dict.fromkeys(where) if c in known]
    if not where:
        raise ValueError("Pick at least one camera.")
    sure = raw.get("sure", logic.MEDIUM)
    if sure not in LEVELS:
        raise ValueError("How sure must be low, medium or high.")
    everyone = set(people)
    return {
        "id": str(raw.get("id") or new_id()),
        "what": what,
        "where": where,
        "ring": bool(raw.get("ring")),
        "sure": sure,
        "every": bool(raw.get("every")),
        "except": sorted({str(n).strip().lower() for n in raw.get("except") or [] if str(n).strip()}),
        "only": [p for p in dict.fromkeys(raw.get("only") or []) if p in everyone],
    }


def spec(alert: Mapping[str, Any]) -> logic.AlertSpec:
    return logic.AlertSpec(
        alert["id"],
        frozenset(alert.get("what") or ()),
        logic.cameras(alert.get("where") or ()),
        bool(alert.get("ring")),
        alert.get("sure", logic.MEDIUM),
        bool(alert.get("every")),
        frozenset(alert.get("except") or ()),
    )


def what_label(token: str, names: Mapping[str, str]) -> str:
    """One thing an alert can be for, as people read it. `names` = token → spelling."""
    if token in GROUPS:
        return GROUPS[token]
    if token.startswith(logic.SPECIES_PREFIX):
        return f"Any {token.removeprefix(logic.SPECIES_PREFIX)}"
    return names.get(token) or token.removeprefix(logic.ANIMAL_PREFIX).replace("_", " ").title()


def label(alert: Mapping[str, Any], names: Mapping[str, str]) -> str:
    return ", ".join(what_label(t, names) for t in alert.get("what") or []) or "Alert"


def gets(alert: Mapping[str, Any], person_id: str, off: Mapping[str, Iterable[str]]) -> bool:
    """Does this person get this alert: it is for them, and they haven't switched it off."""
    only = alert.get("only") or []
    return (not only or person_id in only) and person_id not in (off.get(alert["id"]) or ())


def from_legacy(
    options: Mapping[str, Any],
    animals: Iterable[Mapping[str, Any]],
    alerts_on: Mapping[str, bool],
    critical_on: Mapping[str, bool],
    people: Iterable[str],
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """Before 0.43 → the alert list. What alerted (and rang) where still does.

    `animals` = each animal's saved settings; `alerts_on` / `critical_on` = the old switches
    by their keys ("animal:<slug>", "camera:<slug>", "builtin:<key>"). Returns the alerts,
    and for each one that was switched off, the people it is off for (everyone).
    """
    floor = options.get(CONF_MIN_CONFIDENCE, logic.MEDIUM)
    if floor not in LEVELS:
        floor = logic.MEDIUM
    everyone = list(people)
    alerts: list[dict[str, Any]] = []
    off: dict[str, list[str]] = {}

    def add(what: list[str], where: Iterable[str], on: bool, ring: bool = False, **extra: Any) -> None:
        where = list(where)
        if logic.EVERY in where:
            where = [logic.EVERY]
        if not what or not where:
            return
        alert = {
            "id": new_id(), "what": what, "where": where, "ring": ring,
            "sure": logic.LOW if ring else floor, "every": False, "except": [], "only": [], **extra,
        }
        alerts.append(alert)
        if not on:
            off[alert["id"]] = list(everyone)

    # Your animals. With the same cameras and switch they share a row; all of them
    # everywhere is "Any pet", which a new animal joins by itself (as it alerted before).
    animals = list(animals)
    normal: dict[tuple[tuple[str, ...], bool], list[str]] = {}
    ringing: dict[tuple[tuple[str, ...], bool], list[str]] = {}
    for a in animals:
        key = f"animal:{a[CONF_SLUG]}"
        name = f"{logic.ANIMAL_PREFIX}{a[CONF_SLUG]}"
        alert_at = sorted(a.get(CONF_ALERT_AT, [logic.EVERY]) or [])
        critical_at = sorted(a.get(CONF_CRITICAL_AT) or [])
        if alert_at:
            normal.setdefault((tuple(alert_at), bool(alerts_on.get(key, True))), []).append(name)
        rings = bool(critical_on.get(key))
        if (rings or critical_at) and (critical_at or alert_at):
            ringing.setdefault((tuple(critical_at or alert_at), rings), []).append(name)
    for (where, on), names in normal.items():
        everything = len(names) == len(animals) and logic.EVERY in where
        add([logic.ANY_PET] if everything else names, where, on)
    if not animals:
        add([logic.ANY_PET], [logic.EVERY], True)
    for (where, on), names in ringing.items():
        add(names, where, on, ring=True)

    # Pests, unknown animals, other wildlife and unsure motion.
    for token in logic.BUILTIN_TOKENS:
        default_alert, default_critical = BUILTIN_DEFAULTS[token]
        alert_at = list(options.get(f"{token}_{CONF_ALERT_AT}", default_alert) or [])
        critical_at = list(options.get(f"{token}_{CONF_CRITICAL_AT}", default_critical) or [])
        every = token == logic.TOKEN_PEST  # scared off and back: tell again
        add([token], alert_at, True, every=every)
        rings = bool(critical_on.get(f"builtin:{token}"))
        if rings or critical_at:
            add([token], critical_at or alert_at, rings, ring=True, every=every)

    # A camera where anything rang, except the animals it listed.
    for cam in (options.get(CONF_CAMERAS) or {}).values():
        slug = cam.get(CONF_SLUG)
        rings = bool(critical_on.get(f"camera:{slug}"))
        if slug and rings:
            add(
                [logic.ANYTHING], [slug], True, ring=True,
                **{"except": sorted(n.lower() for n in cam.get(CONF_CRITICAL_EXCEPT) or [])},
            )
    return alerts, off
