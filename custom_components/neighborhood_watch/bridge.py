"""Managing the integration from the detector's own page (off until turned on).

The page can't reach Home Assistant and holds no sign-in to it. Home Assistant asks the
vision service what the page wants (a long poll), does it here, and posts the answer back.
The forms are the integration's own settings flows, turned into plain descriptions the page
can draw, so there is one set of settings and one set of checks. Only this integration's
flows and switches can be touched. An optional password is checked here, not there.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
from pathlib import Path
from secrets import token_urlsafe
import time
from typing import Any

import aiohttp
import probatio

from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store

from .const import (
    CONF_DETECTOR_URL,
    CONF_PAGE_PASSWORD,
    CONF_PAGE_SETTINGS,
    DOMAIN,
    SUBENTRY_ANIMAL,
)

_LOGGER = logging.getLogger(__name__)

POLL_WAIT = 25  # seconds the vision service may hold a poll open
RETRY_AFTER = 30  # after it didn't answer, or is a version without this
FLOW_KEPT = 900  # seconds an opened form may sit unused
WRONG_TRIES = 5
LOCKED_FOR = 60
DATA = f"{DOMAIN}_page_bridge"


def _enabled(entry: ConfigEntry | None) -> bool:
    return bool(entry and entry.options.get(CONF_PAGE_SETTINGS) and entry.options.get(CONF_DETECTOR_URL))


def async_setup_bridge(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Start answering the page, or stop. It outlives reloads: saving a form reloads the
    integration, and the answer to that save still has to get back."""
    running: dict[str, tuple[PageBridge, asyncio.Task]] = hass.data.setdefault(DATA, {})
    current = running.get(entry.entry_id)
    if _enabled(entry):
        if current is None or current[1].done():
            bridge = PageBridge(hass, entry.entry_id)
            task = hass.async_create_background_task(bridge.run(), f"{DOMAIN} detector page")
            running[entry.entry_id] = (bridge, task)
    elif current is not None:
        async_stop_bridge(hass, entry.entry_id)


def async_stop_bridge(hass: HomeAssistant, entry_id: str) -> None:
    if current := hass.data.get(DATA, {}).pop(entry_id, None):
        current[1].cancel()


class PageBridge:
    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self._flows: dict[str, dict[str, Any]] = {}  # flow id -> what kind, its last form
        self._wrong = 0
        self._locked_until = 0.0
        self._strings: dict[str, Any] | None = None

    # --- the poll -------------------------------------------------------------------------

    async def run(self) -> None:
        # Who this Home Assistant is to the vision service, the same after a restart.
        store: Store = Store(self.hass, 1, f"{DOMAIN}.detector_page")
        saved = await store.async_load() or {}
        if not (token := saved.get("token")):
            token = token_urlsafe(24)
            await store.async_save({"token": token})
        away_since: float | None = None
        while True:
            entry = self.hass.config_entries.async_get_entry(self.entry_id)
            if not _enabled(entry):
                return
            if entry.state is not ConfigEntryState.LOADED:  # reloading, or unloaded for good
                away_since = away_since or time.monotonic()
                if time.monotonic() - away_since > 60:
                    return
                await asyncio.sleep(0.5)
                continue
            away_since = None
            url = str(entry.options[CONF_DETECTOR_URL]).strip().rstrip("/")
            try:
                await self.poll(url, token)
            except (TimeoutError, aiohttp.ClientError, ValueError) as err:
                _LOGGER.debug("The detector's page can't be reached: %s", err)
                await asyncio.sleep(RETRY_AFTER)
            except Exception:  # noqa: BLE001 - the loop must survive anything
                _LOGGER.exception("Answering the detector's page failed")
                await asyncio.sleep(RETRY_AFTER)

    async def poll(self, url: str, token: str) -> None:
        """One wait for requests, and their answers posted back."""
        session = async_get_clientsession(self.hass)
        headers = {"X-Home-Token": token}
        async with asyncio.timeout(POLL_WAIT + 15):
            async with session.get(f"{url}/home/requests?wait={POLL_WAIT}", headers=headers) as response:
                response.raise_for_status()
                body = await response.json()
        for request in body.get("requests") or []:
            reply = await self.handle(request)
            async with asyncio.timeout(15):
                async with session.post(
                    f"{url}/home/replies", headers=headers, json={"id": request.get("id"), "reply": reply}
                ) as response:
                    response.raise_for_status()

    # --- one request ----------------------------------------------------------------------

    async def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if not _enabled(entry):
            return {"error": "Managing settings from this page is turned off in Home Assistant."}
        if refused := self._check_password(entry, str(request.get("password") or "")):
            return refused
        body = request.get("body") or {}
        try:
            match body.get("kind"):
                case "overview":
                    return self._overview(entry)
                case "start":
                    return await self._start(entry, str(body.get("flow")), body.get("animal"))
                case "step":
                    return await self._step(str(body.get("flow_id")), body.get("data"), body.get("choice"))
                case "close":
                    self._close(str(body.get("flow_id")))
                    return {"closed": True}
                case "switch":
                    return await self._switch(entry, str(body.get("entity_id")), bool(body.get("on")))
                case "ws":
                    from .panel import async_page_command  # noqa: PLC0415

                    return await async_page_command(self.hass, str(body.get("type")), body.get("data"))
                case "remove_animal":
                    return self._remove_animal(entry, str(body.get("animal")))
        except Exception as err:  # noqa: BLE001 - the page shows what went wrong
            _LOGGER.warning("A request from the detector's page failed: %s", err)
            return {"error": f"Home Assistant couldn't do that: {str(err)[:200] or type(err).__name__}"}
        return {"error": "Home Assistant doesn't know that request: update the integration."}

    def _check_password(self, entry: ConfigEntry, given: str) -> dict[str, Any] | None:
        wanted = str(entry.options.get(CONF_PAGE_PASSWORD) or "")
        if not wanted:
            return None
        if time.monotonic() < self._locked_until:
            return {"password": True, "error": "Too many wrong passwords. Try again in a minute."}
        if hmac.compare_digest(given.encode(), wanted.encode()):
            self._wrong = 0
            return None
        if given:
            self._wrong += 1
            if self._wrong >= WRONG_TRIES:
                self._wrong, self._locked_until = 0, time.monotonic() + LOCKED_FOR
        return {"password": True, "error": "That password is wrong." if given else ""}

    def _overview(self, entry: ConfigEntry) -> dict[str, Any]:
        registry = er.async_get(self.hass)
        switches = []
        for ent in er.async_entries_for_config_entry(registry, entry.entry_id):
            state = self.hass.states.get(ent.entity_id)
            if ent.domain == "switch" and state is not None:
                switches.append({"entity_id": ent.entity_id, "name": state.name, "on": state.state == "on"})
        animals = [
            {"id": sid, "name": sub.title}
            for sid, sub in entry.subentries.items()
            if sub.subentry_type == SUBENTRY_ANIMAL
        ]
        return {
            "overview": {
                "animals": sorted(animals, key=lambda a: a["name"].lower()),
                "switches": sorted(switches, key=lambda s: s["name"].lower()),
            }
        }

    async def _switch(self, entry: ConfigEntry, entity_id: str, on: bool) -> dict[str, Any]:
        ent = er.async_get(self.hass).async_get(entity_id)
        if ent is None or ent.config_entry_id != entry.entry_id or ent.domain != "switch":
            return {"error": "That isn't one of Neighborhood Watch's switches."}
        await self.hass.services.async_call(
            "switch", "turn_on" if on else "turn_off", {"entity_id": entity_id}, blocking=True
        )
        return self._overview(entry)

    def _remove_animal(self, entry: ConfigEntry, animal: str) -> dict[str, Any]:
        sub = entry.subentries.get(animal)
        if sub is None or sub.subentry_type != SUBENTRY_ANIMAL:
            return {"error": "That animal is no longer set up."}
        self.hass.config_entries.async_remove_subentry(entry, animal)
        return self._overview(self.hass.config_entries.async_get_entry(entry.entry_id))

    # --- settings forms -------------------------------------------------------------------

    def _manager(self, kind: str):
        entries = self.hass.config_entries
        return entries.options if kind == "options" else entries.subentries

    async def _start(self, entry: ConfigEntry, flow: str, animal: Any) -> dict[str, Any]:
        for flow_id, kept in list(self._flows.items()):
            if time.monotonic() - kept["used"] > FLOW_KEPT:
                self._close(flow_id)
        if flow == "options":
            result = await self._manager(flow).async_init(entry.entry_id)
        elif flow == "animal":
            context: dict[str, Any] = {"source": "user"}
            if animal:
                if str(animal) not in entry.subentries:
                    return {"error": "That animal is no longer set up."}
                context = {"source": SOURCE_RECONFIGURE, "subentry_id": str(animal)}
            result = await self._manager(flow).async_init((entry.entry_id, SUBENTRY_ANIMAL), context=context)
        else:
            return {"error": "No such settings page."}
        self._flows[result["flow_id"]] = {"kind": flow, "used": time.monotonic(), "fields": []}
        return await self._describe(result)

    async def _step(self, flow_id: str, data: Any, choice: Any) -> dict[str, Any]:
        kept = self._flows.get(flow_id)
        if kept is None:  # only forms this page opened
            return {"error": "That form has expired. Open it again.", "expired": True}
        kept["used"] = time.monotonic()
        if choice is not None:
            payload: dict[str, Any] = {"next_step_id": str(choice)}
        else:
            payload = _filled(kept["fields"], data if isinstance(data, dict) else {})
        try:
            result = await self._manager(kept["kind"]).async_configure(flow_id, payload)
        except (InvalidData, probatio.Invalid) as err:
            return {"invalid": f"Check the form: {str(err)[:200]}"}
        return await self._describe(result)

    def _close(self, flow_id: str) -> None:
        if kept := self._flows.pop(flow_id, None):
            try:
                self._manager(kept["kind"]).async_abort(flow_id)
            except Exception:  # noqa: BLE001 - already gone
                pass

    async def _describe(self, result: dict[str, Any]) -> dict[str, Any]:
        """A flow's result as the page draws it, in the integration's own words."""
        if self._strings is None:
            path = Path(__file__).parent / "translations" / "en.json"
            self._strings = json.loads(await self.hass.async_add_executor_job(path.read_text, "utf-8"))
        flow_id = result["flow_id"]
        kept = self._flows.get(flow_id) or {"kind": "options"}
        root = (
            self._strings["options"] if kept["kind"] == "options"
            else self._strings["config_subentries"][SUBENTRY_ANIMAL]
        )
        if result["type"] in (FlowResultType.CREATE_ENTRY, FlowResultType.ABORT):
            self._flows.pop(flow_id, None)
            reason = result.get("reason")
            saved = result["type"] is FlowResultType.CREATE_ENTRY or reason == "reconfigure_successful"
            return {"done": True, "saved": saved, "message": "Saved." if saved else root.get("abort", {}).get(reason, reason)}
        words = root.get("step", {}).get(result["step_id"], {})
        holders = result.get("description_placeholders") or {}

        def say(text: str | None) -> str:
            text = text or ""
            for key, value in holders.items():
                text = text.replace("{" + key + "}", str(value))
            return text

        page = {"flow_id": flow_id, "title": say(words.get("title")), "description": say(words.get("description"))}
        if result["type"] is FlowResultType.MENU:
            labels = words.get("menu_options", {})
            return {"menu": [{"id": o, "label": labels.get(o, o)} for o in result["menu_options"]], **page}
        schema = result.get("data_schema")
        raw = probatio.to_field_list(schema, custom_serializer=cv.custom_serializer) if schema else []
        errors = result.get("errors") or {}
        fields = self._fields(raw, words, say)
        self._flows[flow_id]["fields"] = fields
        known = {f["name"] for f in fields}
        error_words = root.get("error", {})
        for field in fields:
            if field["name"] in errors:
                field["error"] = say(error_words.get(errors[field["name"]], errors[field["name"]]))
        general = [say(error_words.get(code, code)) for name, code in errors.items() if name not in known]
        return {"form": _shown(fields), "error": " ".join(general), **page}

    def _fields(self, raw: list[dict[str, Any]], words: dict[str, Any], say) -> list[dict[str, Any]]:
        labels, helps = words.get("data", {}), words.get("data_description", {})
        out = []
        for item in raw:
            name = item["name"]
            if item.get("type") == "expandable":
                inner = words.get("sections", {}).get(name, {})
                out.append(
                    {
                        "name": name, "kind": "section", "label": say(inner.get("name") or name),
                        "open": bool(item.get("expanded")), "fields": self._fields(item["schema"], inner, say),
                    }
                )
                continue
            ((kind, config),) = (item.get("selector") or {"text": {}}).items()
            config = config or {}
            suggested = (item.get("description") or {}).get("suggested_value", item.get("default"))
            field: dict[str, Any] = {
                "name": name, "label": say(labels.get(name) or name), "help": say(helps.get(name)),
                "required": bool(item.get("required")), "kind": kind, "value": suggested,
            }
            if kind == "text":
                field["multiline"] = bool(config.get("multiline"))
                if config.get("type") == "password" or name == CONF_PAGE_PASSWORD:
                    # Never sent to the page; left empty it stays as it was.
                    field.update(kind="password", value=None, kept=suggested)
            elif kind == "number":
                field.update({k: config.get(k) for k in ("min", "max", "step")}, unit=config.get("unit_of_measurement"))
            elif kind == "select":
                translated = (
                    self._strings.get("selector", {}).get(config.get("translation_key"), {}).get("options", {})
                )
                field["options"] = [
                    {"value": o, "label": translated.get(o, o)} if isinstance(o, str) else o
                    for o in config.get("options", [])
                ]
                field.update(multiple=bool(config.get("multiple")), custom=bool(config.get("custom_value")))
            elif kind == "entity":
                field.update(kind="select", options=self._entities(config), multiple=bool(config.get("multiple")))
            elif kind not in ("boolean", "time", "datetime", "object"):
                # A file or a media picker: left as it is; changed in Home Assistant.
                field.update(kind="elsewhere", value=None, kept=suggested)
            out.append(field)
        return out

    def _entities(self, config: dict[str, Any]) -> list[dict[str, str]]:
        def listed(value: Any) -> set[str]:
            return set(value if isinstance(value, list) else [value] if value else [])

        filters = config.get("filter") or [config]
        filters = filters if isinstance(filters, list) else [filters]
        include, exclude = listed(config.get("include_entities")), listed(config.get("exclude_entities"))
        out = []
        for state in self.hass.states.async_all():
            fits = any(
                (not listed(f.get("domain")) or state.domain in listed(f.get("domain")))
                and (not listed(f.get("device_class")) or state.attributes.get("device_class") in listed(f.get("device_class")))
                for f in filters
            )
            if fits and (not include or state.entity_id in include) and state.entity_id not in exclude:
                out.append({"value": state.entity_id, "label": f"{state.name} ({state.entity_id})"})
        return sorted(out, key=lambda o: o["label"].lower())


def _shown(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The fields as the page may see them: without the values it is never sent."""
    return [
        {k: _shown(v) if k == "fields" else v for k, v in field.items() if k != "kept"}
        for field in fields
    ]


def _filled(fields: list[dict[str, Any]], data: dict[str, Any]) -> dict[str, Any]:
    """What the page sent, with what it never saw put back (a password, a sound)."""
    out: dict[str, Any] = {}
    for field in fields:
        name, kind = field["name"], field["kind"]
        if kind == "section":
            out[name] = _filled(field["fields"], data.get(name) if isinstance(data.get(name), dict) else {})
        elif kind == "elsewhere" or (kind == "password" and not data.get(name)):
            if field.get("kept") not in (None, ""):
                out[name] = field["kept"]
        elif data.get(name) is not None:
            out[name] = data[name]
    return out
