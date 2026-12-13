"""Sidebar panel: the detector and its training, read and changed through the integration so
the browser never has to reach the vision service itself (it may be http on the LAN while
Home Assistant is https, or the user may be away from home)."""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
import weakref
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp

try:  # Home Assistant 2026.10 replaced voluptuous with probatio (same API).
    import probatio as vol
except ImportError:  # pragma: no cover - older Home Assistant
    import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import alertlist, logic
from .const import (
    CONF_ALERT_LIST,
    CONF_CRITICAL_SOUND,
    CONF_CRITICAL_VOLUME,
    CONF_DATASET,
    CONF_MISSING_ALERTS,
    CONF_MUTED,
    CONF_NAME,
    CONF_NOTIFY,
    CONF_PEOPLE,
    CONF_PERSON,
    CONF_QUIET_END,
    CONF_QUIET_MODE,
    CONF_QUIET_START,
    CONF_QUIET_TIMES,
    CONF_QUIET_ZONES,
    CONF_SECOND_OPINION,
    DOMAIN,
    NAME,
    QUIET_NONE,
    QUIET_NORMAL,
)
from .engine import WatchEngine

PANEL_URL = f"/{DOMAIN}/neighborhood-watch-panel.js"
FONT_URL = f"/{DOMAIN}/GoogleSans.woff2"
PANEL_PATH = "neighborhood-watch"

_LOGGER = logging.getLogger(__name__)

# One number per running engine, so the page can tell a reload (after a save) has happened.
_LOADS: weakref.WeakKeyDictionary[WatchEngine, int] = weakref.WeakKeyDictionary()
_COUNTER = itertools.count(1)


def _engine(hass: HomeAssistant) -> WatchEngine | None:
    return next(
        (
            e.runtime_data
            for e in hass.config_entries.async_loaded_entries(DOMAIN)
            if isinstance(getattr(e, "runtime_data", None), WatchEngine)
        ),
        None,
    )


class VisionError(Exception):
    """The vision service is not set up, did not answer, or refused."""

    def __init__(self, code: str, message: str = "", status: int = 0) -> None:
        super().__init__(message or code)
        self.code, self.status = code, status


async def _vision(hass: HomeAssistant, method: str, path: str, body: Any = None) -> Any:
    watch = _engine(hass)
    url = watch.detector_url if watch else ""
    if not url:
        raise VisionError("not_configured")
    try:
        async with asyncio.timeout(15):
            response = await async_get_clientsession(hass).request(method, f"{url}{path}", json=body)
            text = await response.text()
    except (TimeoutError, aiohttp.ClientError) as err:
        raise VisionError("unreachable", str(err) or type(err).__name__) from err
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if response.status >= 400:
        error = data.get("error") if isinstance(data, dict) else None
        raise VisionError("refused", error or f"The service answered {response.status}", response.status)
    if data is None:
        raise VisionError("unreachable", "The service didn't answer with JSON")
    return data


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/vision"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_vision(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """Everything the panel shows, in one answer (errors included, so the page can explain)."""
    watch = _engine(hass)
    result: dict[str, Any] = {"loaded": watch is not None, "url": watch.detector_url if watch else ""}
    rows = watch.detector_week() if watch else []  # the Detector agreement sensor's numbers
    if rows:
        result["agreement"] = {
            "percent": round(100 * sum(r["kind"] == "agree" for r in rows) / len(rows)),
            "misses": sum(r["kind"] == "miss" for r in rows),
        }
    named = watch.local_week() if watch else []  # the trained model's names this week
    if named:
        answered = [r for r in named if not r["used"] and r["answer"] not in ("No answer", "")]
        result["naming"] = {
            "named": len(named),
            "saved": sum(r["used"] for r in named),  # sightings named without an AI call
            "agree": round(100 * sum(r["local"] == r["answer"] for r in answered) / len(answered))
            if answered
            else None,
        }
    try:
        result["health"], result["train"] = await asyncio.gather(
            _vision(hass, "GET", "/health"), _vision(hass, "GET", "/train")
        )
        try:
            result["history"] = await _vision(hass, "GET", "/train/history")
        except VisionError as err:
            if err.status != 404:
                raise
            result["outdated"] = True  # a vision service from before the settings page
    except VisionError as err:
        result["error"] = {"code": err.code, "message": str(err)}
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/roster"})
@websocket_api.require_admin
@callback
def ws_roster(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """Who and what is set up, for the page's lists (changes go through the settings flows)."""
    watch = _engine(hass)
    if watch is None:
        connection.send_result(msg["id"], {"loaded": False})
        return
    entry_id = watch.entry.entry_id
    entities = er.async_get(hass)

    def critical(owner: str, key: str = "critical_alerts") -> str | None:
        """The entity id of one of its switches (switch.py's unique ids)."""
        return entities.async_get_entity_id("switch", DOMAIN, f"{entry_id}_{owner}_{key}")

    strict = watch.strict_keys()
    if watch not in _LOADS:
        _LOADS[watch] = next(_COUNTER)
    connection.send_result(
        msg["id"],
        {
            "loaded": True,
            "entry_id": entry_id,
            "loaded_at": _LOADS[watch],  # changes when the integration reloads
            "dataset": bool(watch.options.get(CONF_DATASET, True)),
            "second_opinion": bool(watch.options.get(CONF_SECOND_OPINION)),
            "cameras": [
                {"id": c.subentry_id, "name": c.name, "camera": c.camera}
                for c in sorted(watch.cameras.values(), key=lambda c: c.name.lower())
            ],
            "people": [
                {
                    "id": r.subentry_id,
                    "name": r.name,
                    "person": r.person,
                    "critical": critical(r.subentry_id, "person_critical"),
                }
                for r in sorted(watch.recipients, key=lambda r: r.name.lower())
            ],
            "animals": [
                {
                    "id": a.subentry_id,
                    "name": a.name,
                    "species": a.species,
                    "appearance": ({"preset": a.sprite} if a.sprite else {}) | (a.appearance or {}) or None,
                    "missing": critical(a.subentry_id, "missing_mode"),
                    # Priority, Always strict, new or not seen lately: only a second model confirms it.
                    "needs_second_opinion": a.priority or a.key in strict,
                }
                for a in sorted(watch.animals.values(), key=lambda a: a.name.lower())
            ],
        },
    )


# --- the Alerts tab: the alert list, and each person's settings ---

# What the page may change about a person, and how each is checked (ValueError in plain words).
def _person_changes(changes: dict[str, Any], stored: dict[str, Any], services: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in changes.items():
        if key == CONF_NOTIFY:
            value = str(value or "").strip().removeprefix("notify.")
            if not value or (value != stored.get(CONF_NOTIFY) and value not in services):
                raise ValueError("Pick a phone or notify service that exists.")
        elif key == CONF_CRITICAL_SOUND:
            value = str(value or "").strip() or "default"
        elif key == CONF_CRITICAL_VOLUME:
            value = min(1.0, max(0.1, float(value)))
        elif key == CONF_MISSING_ALERTS:
            value = bool(value)
        elif key == CONF_MUTED:
            value = sorted({str(n).strip().lower() for n in value or [] if str(n).strip()})
        elif key == CONF_QUIET_ZONES:
            value = [str(z) for z in value or [] if str(z).startswith("zone.")]
        elif key in (CONF_QUIET_START, CONF_QUIET_END):
            value = str(value).strip() if value else None
        elif key == CONF_QUIET_TIMES:
            value = _quiet_times(value)
        elif key == CONF_QUIET_MODE:
            if value not in (QUIET_NORMAL, QUIET_NONE):
                raise ValueError("Unknown quiet setting.")
        else:
            raise ValueError(f"{key} can't be changed here.")
        out[key] = value
    if CONF_QUIET_TIMES in out:
        # The first window is also kept where Configure's own form reads it.
        first = out[CONF_QUIET_TIMES][0] if out[CONF_QUIET_TIMES] else [None, None]
        out[CONF_QUIET_START], out[CONF_QUIET_END] = first[:2]
    elif CONF_QUIET_START in out or CONF_QUIET_END in out:
        pair = [{**stored, **out}.get(CONF_QUIET_START), {**stored, **out}.get(CONF_QUIET_END)]
        was = list(stored.get(CONF_QUIET_TIMES) or [])
        first = [[*pair, *was[0][2:]]] if was else [pair]  # the first window keeps its days
        out[CONF_QUIET_TIMES] = _quiet_times((first if any(pair) else []) + was[1:])
    merged = {**stored, **out}
    if merged.get(CONF_QUIET_ZONES) and not merged.get(CONF_PERSON):
        raise ValueError("Quiet places go by where their Home Assistant person is: none is set for them.")
    return out


def _quiet_times(value: Any) -> list[list[str]]:
    """Quiet-hours windows as stored: [[start, end], ...], each once, in time order."""
    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    windows: list[list[Any]] = []
    for window in value or []:
        if isinstance(window, dict):
            window = [window.get("start"), window.get("end"), window.get("days") or []]
        pair, days = list(window[:2]), (window[2] if len(window) > 2 else [])
        times = [dt_util.parse_time(str(t)) if t else None for t in pair]
        if len(times) != 2 or None in times or times[0] == times[1]:
            raise ValueError("Quiet hours need a start and an end, at different times.")
        stored: list[Any] = [t.strftime("%H:%M:%S") for t in times]
        if days := alertlist.days(days):  # every day is stored without days
            stored.append(days)
        if stored not in windows:
            windows.append(stored)
    return sorted(windows, key=lambda w: (w[0], w[1], w[2:] or [[]]))


def _picture(hass: HomeAssistant, person: str | None) -> str | None:
    state = hass.states.get(person) if person else None
    return state.attributes.get("entity_picture") if state else None


def _color(hass: HomeAssistant, person: str | None) -> str | None:
    """The person's own colour: the base colour Material You Utilities keeps for their Home
    Assistant user, then its colour for everyone."""
    state = hass.states.get(person) if person else None
    user = state.attributes.get("user_id") if state else None
    base = "input_text.material_you_base_color"
    for entity in ([f"{base}_{user}"] if user else []) + [base]:
        found = hass.states.get(entity)
        if found and re.fullmatch(r"#[0-9a-fA-F]{6}", found.state.strip()):
            return found.state.strip()
    return None


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/alerts"})
@websocket_api.require_admin
@callback
def ws_alerts(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """Everything the Alerts tab shows: the alerts, the people, and what can be picked."""
    from .config_flow import _notify_services, _phone_names  # noqa: PLC0415

    watch = _engine(hass)
    if watch is None:
        connection.send_result(msg["id"], {"loaded": False})
        return
    stored = watch.entry.options.get(CONF_PEOPLE) or {}
    set_up = {r.person for r in watch.recipients if r.person}
    species = sorted({a.species for a in watch.animals.values() if a.species})
    pests = watch.pests
    what = [
        *({"token": f"{logic.SPECIES_PREFIX}{s}", "label": f"Any {s}", "group": "group"} for s in species),
        {"token": logic.ANY_PET, "label": "Any named animal", "group": "group"},
        {"token": logic.ANY_WILDLIFE, "label": "Any wildlife", "group": "group"},
        {"token": logic.ANYTHING, "label": "Anything at all", "group": "group"},
        *(
            {"token": a.named.token, "label": a.name, "group": "animal"}
            for a in sorted(watch.animals.values(), key=lambda a: a.name.lower())
        ),
        *({"token": w.lower(), "label": w, "group": "wildlife", "pest": w.lower() in pests} for w in watch.wildlife),
        *({"token": token, "label": name, "group": "other"} for token, name in logic.BUILTIN_TOKENS.items()),
    ]
    phones = _phone_names(hass)
    connection.send_result(
        msg["id"],
        {
            "loaded": True,
            "alerts": [
                {**a, "label": watch.alert_label(a), "off": list(watch.alert_off.get(a["id"]) or [])}
                for a in watch.alert_list
            ],
            "people": [
                {
                    "id": r.subentry_id,
                    "name": r.name,
                    "person": r.person,
                    "picture": _picture(hass, r.person),
                    "color": _color(hass, r.person),
                    "ring": watch.person_critical_on(r),
                    CONF_NOTIFY: r.notify,
                    CONF_CRITICAL_SOUND: r.sound,
                    CONF_CRITICAL_VOLUME: r.volume,
                    CONF_MISSING_ALERTS: r.missing_alerts,
                    CONF_MUTED: sorted(r.muted),
                    CONF_QUIET_ZONES: r.quiet_zones,
                    CONF_QUIET_START: r.quiet_start,
                    CONF_QUIET_END: r.quiet_end,
                    CONF_QUIET_TIMES: [[s, e, list(days)] if days else [s, e] for s, e, days in r.quiet_times],
                    CONF_QUIET_MODE: (stored.get(r.subentry_id) or {}).get(CONF_QUIET_MODE) or QUIET_NORMAL,
                }
                for r in sorted(watch.recipients, key=lambda r: r.name.lower())
            ],
            # Home Assistant people who don't get alerts yet.
            "others": [
                {"person": s.entity_id, "name": s.name, "picture": s.attributes.get("entity_picture")}
                for s in sorted(hass.states.async_all("person"), key=lambda s: s.name.lower())
                if s.entity_id not in set_up
            ],
            "cameras": [
                {"slug": c.slug, "name": c.name} for c in sorted(watch.cameras.values(), key=lambda c: c.name.lower())
            ],
            "what": what,
            "zones": [
                {"zone": s.entity_id, "name": s.name}
                for s in sorted(hass.states.async_all("zone"), key=lambda s: s.name.lower())
            ],
            "phones": [{"service": s, "name": phones.get(s, s)} for s in _notify_services(hass)],
        },
    )


def _watch_or_error(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> WatchEngine | None:
    watch = _engine(hass)
    if watch is None:
        connection.send_error(msg["id"], "not_loaded", "Neighborhood Watch isn't running.")
    return watch


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/alerts/save", vol.Required("alert"): dict})
@websocket_api.require_admin
@callback
def ws_alert_save(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """A new alert (no id) or a changed one. The integration reloads, so its switch follows."""
    if (watch := _watch_or_error(hass, connection, msg)) is None:
        return
    try:
        alert = alertlist.clean(
            msg["alert"], [c.slug for c in watch.cameras.values()], [r.subentry_id for r in watch.recipients]
        )
    except (ValueError, TypeError) as err:
        connection.send_error(msg["id"], "invalid", str(err))
        return
    alerts = watch.alert_list
    at = next((i for i, a in enumerate(alerts) if a["id"] == alert["id"]), None)
    if at is None:
        alerts.append(alert)
    else:
        alerts[at] = alert
    watch.async_save_options({CONF_ALERT_LIST: alerts})
    connection.send_result(msg["id"], {"id": alert["id"]})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/alerts/delete", vol.Required("alert_id"): str})
@websocket_api.require_admin
@callback
def ws_alert_delete(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    if (watch := _watch_or_error(hass, connection, msg)) is None:
        return
    watch.async_save_options({CONF_ALERT_LIST: [a for a in watch.alert_list if a["id"] != msg["alert_id"]]})
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/alerts/toggle",
        vol.Required("alert_id"): str,
        vol.Required("person"): str,
        vol.Required("on"): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_alert_toggle(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """One person switches an alert off or on for themselves."""
    if (watch := _watch_or_error(hass, connection, msg)) is None:
        return
    await watch.async_set_alert(msg["alert_id"], [msg["person"]], msg["on"])
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/person/save",
        vol.Required("person_id"): str,
        vol.Optional("changes", default=dict): dict,
        vol.Optional("ring"): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_person_save(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """A person's alert settings; `ring` is their "can ring through silent mode" switch."""
    from .config_flow import _notify_services  # noqa: PLC0415

    if (watch := _watch_or_error(hass, connection, msg)) is None:
        return
    stored = (watch.entry.options.get(CONF_PEOPLE) or {}).get(msg["person_id"])
    person = next((r for r in watch.recipients if r.subentry_id == msg["person_id"]), None)
    if stored is None or person is None:
        connection.send_error(msg["id"], "not_found", "That person isn't set up any more.")
        return
    try:
        changes = _person_changes(msg["changes"], dict(stored), _notify_services(hass))
    except (ValueError, TypeError) as err:
        connection.send_error(msg["id"], "invalid", str(err))
        return
    if "ring" in msg:
        await watch.async_set_critical(person.switch_key, msg["ring"])
    watch.async_update_person(msg["person_id"], changes)
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/alerts/test", vol.Required("alert_id"): str, vol.Required("person"): str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_alert_test(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """Send this alert to this person's phone now, as it would arrive."""
    if (watch := _watch_or_error(hass, connection, msg)) is None:
        return
    try:
        connection.send_result(msg["id"], await watch.async_test_alert(msg["alert_id"], msg["person"]))
    except ValueError as err:
        connection.send_error(msg["id"], "not_found", str(err))


# What "Copy to" carries over: everything about alerts, nothing about who or which phone.
COPIED = (
    CONF_CRITICAL_SOUND, CONF_CRITICAL_VOLUME, CONF_MISSING_ALERTS, CONF_MUTED,
    CONF_QUIET_ZONES, CONF_QUIET_START, CONF_QUIET_END, CONF_QUIET_TIMES, CONF_QUIET_MODE,
)


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/person/copy", vol.Required("source"): str, vol.Required("target"): str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_person_copy(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """One person's whole alert setup onto another: which alerts they get, their quiet
    places and hours, sound, mutes, and whether alerts can ring."""
    if (watch := _watch_or_error(hass, connection, msg)) is None:
        return
    people = {r.subentry_id: r for r in watch.recipients}
    stored = watch.entry.options.get(CONF_PEOPLE) or {}
    source, target = people.get(msg["source"]), people.get(msg["target"])
    if source is None or target is None or source is target:
        connection.send_error(msg["id"], "not_found", "Pick two different people who are set up.")
        return
    changes = {k: stored[source.subentry_id].get(k) for k in COPIED if k in stored[source.subentry_id]}
    if changes.get(CONF_QUIET_ZONES) and not target.person:
        changes[CONF_QUIET_ZONES] = []  # quiet places go by a Home Assistant person
    for alert in watch.alert_list:
        only = alert.get("only") or []
        if not only or target.subentry_id in only:
            await watch.async_set_alert(alert["id"], [target.subentry_id], watch.alert_gets(alert, source))
    await watch.async_set_critical(target.switch_key, watch.person_critical_on(source))
    watch.async_update_person(target.subentry_id, changes)
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/person/add", vol.Required("person"): str})
@websocket_api.require_admin
@callback
def ws_person_add(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """A Home Assistant person starts getting alerts, on the phone that is theirs."""
    from uuid import uuid4  # noqa: PLC0415

    from .config_flow import _notify_services, _phone_person, _recipient_data  # noqa: PLC0415

    if (watch := _watch_or_error(hass, connection, msg)) is None:
        return
    state = hass.states.get(msg["person"])
    phone = next(
        (
            s for s in _notify_services(hass)
            if s.startswith("mobile_app_") and (p := _phone_person(hass, s)) is not None and p.entity_id == msg["person"]
        ),
        None,
    )
    if state is None or phone is None:
        connection.send_error(
            msg["id"], "no_phone",
            "No phone with the Home Assistant app was found for them. Add them under Configure → Alerts and people → People.",
        )
        return
    people = dict(watch.entry.options.get(CONF_PEOPLE) or {})
    pid = uuid4().hex
    people[pid] = _recipient_data(
        {CONF_NAME: state.name, CONF_PERSON: state.entity_id, CONF_NOTIFY: phone, CONF_MISSING_ALERTS: True}
    )
    watch.async_save_options({CONF_PEOPLE: people})
    connection.send_result(msg["id"], {"id": pid})


class _PageConnection:
    """Stands in for a websocket connection when the detector's page sends one of the
    Alerts tab's commands through the bridge (which has checked the page's password)."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.user = SimpleNamespace(is_admin=True)
        self.answer: asyncio.Future[dict] = hass.loop.create_future()

    def _set(self, answer: dict) -> None:
        if not self.answer.done():
            self.answer.set_result(answer)

    def send_result(self, _id: int, result: Any = None) -> None:
        self._set({"result": {} if result is None else result})

    def send_error(self, _id: int, _code: str, message: str, *_a: Any, **_k: Any) -> None:
        self._set({"error": message})

    def async_handle_exception(self, _msg: dict, err: Exception) -> None:
        self._set({"error": str(err) or type(err).__name__})


async def async_page_command(hass: HomeAssistant, kind: str, data: Any) -> dict[str, Any]:
    """One of the Alerts tab's commands, from the detector's page: the same code the
    sidebar page runs, so both pages change the same settings."""
    handler = PAGE_COMMANDS.get(kind)
    if handler is None:
        return {"error": "Home Assistant doesn't know that request: update the integration."}
    msg = {**(data if isinstance(data, dict) else {}), "type": kind, "id": 1}
    try:
        if schema := handler._ws_schema:  # noqa: SLF001 - False for a command that takes nothing
            msg = schema(msg)
    except vol.Invalid as err:
        return {"error": f"Home Assistant refused that: {str(err)[:200]}"}
    connection = _PageConnection(hass)
    handler(hass, connection, msg)
    async with asyncio.timeout(25):
        return await connection.answer


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/vision/settings", vol.Required("changes"): dict}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_vision_settings(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    try:
        answer = await _vision(hass, "POST", "/settings", msg["changes"])
    except VisionError as err:
        connection.send_error(msg["id"], err.code, str(err))
        return
    connection.send_result(msg["id"], answer)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/vision/train"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_vision_train(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    await _vision_post(hass, connection, msg, "/train")


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/vision/train_stop"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_vision_train_stop(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """Stop the training round that is running (it is never promoted)."""
    await _vision_post(hass, connection, msg, "/train/stop")


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/vision/train_undo"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_vision_train_undo(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """Serve the model from before the last promoted round again."""
    await _vision_post(hass, connection, msg, "/train/undo")


async def _vision_post(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict, path: str) -> None:
    try:
        answer = await _vision(hass, "POST", path, {})
    except VisionError as err:
        connection.send_error(msg["id"], err.code, str(err))
        return
    connection.send_result(msg["id"], answer)


async def async_register_panel(hass: HomeAssistant, version: str) -> None:
    for command in (
        ws_roster, ws_vision, ws_vision_settings, ws_vision_train, ws_vision_train_stop, ws_vision_train_undo,
        ws_alerts, ws_alert_save, ws_alert_delete, ws_alert_toggle, ws_alert_test, ws_person_save, ws_person_copy, ws_person_add,
    ):
        websocket_api.async_register_command(hass, command)
    if getattr(hass, "http", None) is None or "frontend" not in hass.config.components:
        return
    from homeassistant.components import panel_custom  # noqa: PLC0415
    from homeassistant.components.http import StaticPathConfig  # noqa: PLC0415

    folder = Path(__file__).parent / "frontend"
    try:  # the page is an extra: never let it stop the integration from loading
        await hass.http.async_register_static_paths(
            [
                StaticPathConfig(PANEL_URL, str(folder / "neighborhood-watch-panel.js"), False),
                # The Detector tab's wording, shared with the vision service's own page.
                StaticPathConfig(
                    f"/{DOMAIN}/neighborhood-watch-detector.js", str(folder / "neighborhood-watch-detector.js"), False
                ),
                # The Alerts tab.
                StaticPathConfig(
                    f"/{DOMAIN}/neighborhood-watch-alerts.js", str(folder / "neighborhood-watch-alerts.js"), False
                ),
                StaticPathConfig(FONT_URL, str(folder / "GoogleSans.woff2"), True),
            ]
        )
        await panel_custom.async_register_panel(
            hass,
            frontend_url_path=PANEL_PATH,
            webcomponent_name="neighborhood-watch-panel",
            sidebar_title=NAME,
            sidebar_icon="mdi:cat",
            module_url=f"{PANEL_URL}?v={version}",
            # The review list is the dashboard card's; the page loads it if it isn't yet.
            config={"font": FONT_URL, "card": f"/{DOMAIN}/neighborhood-watch-card.js?v={version}"},
            require_admin=True,
        )
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Couldn't add the Neighborhood Watch page to the sidebar")


# What the detector's page may send: the Alerts tab's commands, nothing else.
PAGE_COMMANDS = {
    f"{DOMAIN}/{name}": handler
    for name, handler in (
        ("alerts", ws_alerts), ("alerts/save", ws_alert_save), ("alerts/delete", ws_alert_delete),
        ("alerts/toggle", ws_alert_toggle), ("alerts/test", ws_alert_test), ("person/save", ws_person_save),
        ("person/copy", ws_person_copy), ("person/add", ws_person_add),
    )
}
