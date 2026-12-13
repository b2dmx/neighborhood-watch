"""Managing the settings from the detector's page: Home Assistant's side of it."""

from __future__ import annotations

import pytest

from custom_components.neighborhood_watch.bridge import DATA, PageBridge, async_stop_bridge
from custom_components.neighborhood_watch.diagnostics import async_get_config_entry_diagnostics

from .helpers import watch  # noqa: F401 - watch is a fixture

URL = "http://vision:8765"


async def _page(hass, watch, password: str = ""):
    """The page turned on (its background poll stopped: requests are handed over directly)."""
    entry = watch["entry"]
    options = {**entry.options, "detector_url": URL, "page_settings": True, "page_password": password}
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.async_block_till_done()
    async_stop_bridge(hass, entry.entry_id)
    bridge = PageBridge(hass, entry.entry_id)

    async def ask(kind: str, given: str = password, **body):
        reply = await bridge.handle({"id": "1", "password": given, "body": {"kind": kind, **body}})
        await hass.async_block_till_done()
        return reply

    return ask


def _field(page, *path):
    fields = page["form"]
    for name in path:
        found = next(f for f in fields if f["name"] == name)
        fields = found.get("fields", [])
    return found


async def test_it_does_nothing_until_turned_on(hass, watch):
    entry = watch["entry"]
    reply = await PageBridge(hass, entry.entry_id).handle({"body": {"kind": "overview"}})
    assert "turned off" in reply["error"] and not hass.data.get(DATA)


async def test_the_overview_lists_animals_and_only_its_own_switches(hass, watch):
    ask = await _page(hass, watch)
    overview = (await ask("overview"))["overview"]
    assert [a["name"] for a in overview["animals"]] == ["Luna", "Milo"]
    missing = next(s for s in overview["switches"] if s["entity_id"] == "switch.milo_missing_mode")
    assert missing["on"] is False
    await ask("switch", entity_id="switch.milo_missing_mode", on=True)
    assert hass.states.get("switch.milo_missing_mode").state == "on"
    assert "isn't one" in (await ask("switch", entity_id="light.porch", on=False))["error"]
    assert hass.states.get("light.porch").state == "on"


async def test_a_settings_form_is_described_saved_and_checked(hass, watch):
    ask = await _page(hass, watch)
    menu = await ask("start", flow="options")
    assert [m["id"] for m in menu["menu"]] == ["cameras", "schedule", "alerts_menu", "ai_menu"]
    assert menu["menu"][1]["label"] == "When to watch"
    menu = await ask("step", flow_id=menu["flow_id"], choice="alerts_menu")
    form = await ask("step", flow_id=menu["flow_id"], choice="alerts")
    assert form["title"] and _field(form, "alerts")["kind"] == "boolean"
    early = _field(form, "early_alert")
    assert early["kind"] == "select" and "off" in {o["value"] for o in early["options"]}
    assert early["label"]
    done = await ask(
        "step", flow_id=form["flow_id"],
        data={"alerts": False, "early_alert": "off", "correction_buttons": True},
    )
    assert done == {"done": True, "saved": True, "message": "Saved."}
    options = watch["entry"].options
    assert (options["alerts"], options["early_alert"]) == (False, "off")
    # The form is gone: only forms this page opened and still holds can be sent to.
    assert (await ask("step", flow_id=form["flow_id"], data={}))["expired"] is True


async def test_nonsense_is_refused_and_nothing_is_saved(hass, watch):
    ask = await _page(hass, watch)
    menu = await ask("start", flow="options")
    form = await ask("step", flow_id=menu["flow_id"], choice="schedule")
    reply = await ask("step", flow_id=form["flow_id"], data={"night_start": "soon"})
    assert reply["invalid"].startswith("Check the form")
    assert watch["entry"].options.get("night_start") != "soon"


async def test_entities_are_offered_by_kind(hass, watch):
    ask = await _page(hass, watch)
    menu = await ask("start", flow="options")
    menu = await ask("step", flow_id=menu["flow_id"], choice="ai_menu")
    form = await ask("step", flow_id=menu["flow_id"], choice="models")
    offered = [o["value"] for o in _field(form, "first_look")["options"]]
    assert offered and all(v.startswith("ai_task.") for v in offered)


async def test_animals_can_be_added_edited_and_removed(hass, watch):
    ask = await _page(hass, watch)
    form = await ask("start", flow="animal")
    assert _field(form, "name")["required"] and _field(form, "reference_upload")["kind"] == "elsewhere"
    data = {"name": "Pepper", "species": "cat", "looks": {}, "rules": {}, "last_seen": {}}
    done = await ask("step", flow_id=form["flow_id"], data=data)
    assert done.get("saved") is True, done
    overview = (await ask("overview"))["overview"]
    pepper = next(a["id"] for a in overview["animals"] if a["name"] == "Pepper")
    form = await ask("start", flow="animal", animal=pepper)
    assert _field(form, "name")["value"] == "Pepper"
    overview = (await ask("remove_animal", animal=pepper))["overview"]
    assert "Pepper" not in [a["name"] for a in overview["animals"]]


async def test_the_password_is_checked_here_and_never_sent_back(hass, watch):
    ask = await _page(hass, watch, password="open sesame")
    assert await ask("overview", given="") == {"password": True, "error": ""}
    assert (await ask("overview", given="nope"))["error"] == "That password is wrong."
    assert "overview" in await ask("overview")
    menu = await ask("start", flow="options")
    menu = await ask("step", flow_id=menu["flow_id"], choice="ai_menu")
    form = await ask("step", flow_id=menu["flow_id"], choice="detector")
    field = _field(form, "page", "page_password")
    assert field["kind"] == "password" and field["value"] is None and "open sesame" not in str(form)
    # Saved with the field left empty: the password stays.
    data = {
        "detector_url": URL, "detector_use": "names",
        "page": {"page_settings": True}, "fine_tuning": {"detector_min": 0.2},
    }
    done = await ask("step", flow_id=form["flow_id"], data=data)
    assert done.get("saved") is True, done
    assert watch["entry"].options["page_password"] == "open sesame"
    async_stop_bridge(hass, watch["entry"].entry_id)
    diagnostics = await async_get_config_entry_diagnostics(hass, watch["entry"])
    assert "open sesame" not in str(diagnostics)


async def test_wrong_guesses_lock_it_for_a_while(hass, watch):
    ask = await _page(hass, watch, password="open sesame")
    for _ in range(5):
        await ask("overview", given="guess")
    assert "Too many" in (await ask("overview"))["error"]


async def test_a_poll_takes_requests_and_posts_the_answers(hass, watch, aioclient_mock):
    await _page(hass, watch)
    waiting = {"requests": [{"id": "7", "password": "", "body": {"kind": "overview"}}]}
    aioclient_mock.get(f"{URL}/home/requests", json=waiting)
    aioclient_mock.post(f"{URL}/home/replies", json={"taken": True})
    await PageBridge(hass, watch["entry"].entry_id).poll(URL, "token-1")
    (_method, _url, sent, headers) = aioclient_mock.mock_calls[-1]
    assert sent["id"] == "7" and "overview" in sent["reply"] and headers["X-Home-Token"] == "token-1"


@pytest.mark.parametrize("kind", ["drop_everything", None])
async def test_an_unknown_request_changes_nothing(hass, watch, kind):
    ask = await _page(hass, watch)
    assert "update the integration" in (await ask(kind))["error"]


def _as_the_page_sends(fields):
    """What home-ui.js collects from a form left as it was drawn."""
    data = {}
    for f in fields:
        value = f.get("value")
        if f["kind"] == "section":
            data[f["name"]] = _as_the_page_sends(f["fields"])
        elif f["kind"] == "boolean":
            data[f["name"]] = value is True
        elif f["kind"] == "select" and f.get("multiple"):
            data[f["name"]] = list(value or [])
        elif f["kind"] not in ("elsewhere", "password") and value not in (None, ""):
            data[f["name"]] = value
    return data


@pytest.mark.parametrize(
    "path",
    [
        ("schedule",), ("alerts_menu", "alerts"), ("alerts_menu", "pests"),
        ("alerts_menu", "notifications"), ("ai_menu", "models"), ("ai_menu", "detector"),
        ("ai_menu", "training"), ("ai_menu", "identification"),
        ("alerts_menu", "people", "first"), ("cameras", "first"),
    ],
)
async def test_saving_a_page_unchanged_changes_nothing(hass, watch, path, aioclient_mock):
    aioclient_mock.get(f"{URL}/health", json={"ok": True})
    ask = await _page(hass, watch)

    async def open_and_save():
        reply = await ask("start", flow="options")
        for step in path:
            if step == "first":  # pick the first person or camera in the list
                field = reply["form"][0]
                reply = await ask("step", flow_id=reply["flow_id"], data={field["name"]: field["options"][0]["value"]})
            else:
                reply = await ask("step", flow_id=reply["flow_id"], choice=step)
        done = await ask("step", flow_id=reply["flow_id"], data=_as_the_page_sends(reply["form"]))
        async_stop_bridge(hass, watch["entry"].entry_id)
        assert done.get("saved") is True, (done, _as_the_page_sends(reply["form"]))
        return dict(watch["entry"].options)

    first = await open_and_save()  # the first save may write out defaults
    assert await open_and_save() == first


async def test_saving_an_animal_unchanged_keeps_it(hass, watch):
    ask = await _page(hass, watch)
    overview = (await ask("overview"))["overview"]
    for animal in overview["animals"]:
        before = dict(watch["entry"].subentries[animal["id"]].data)
        form = await ask("start", flow="animal", animal=animal["id"])
        done = await ask("step", flow_id=form["flow_id"], data=_as_the_page_sends(form["form"]))
        async_stop_bridge(hass, watch["entry"].entry_id)
        assert done.get("saved") is True, done
        after = dict(watch["entry"].subentries[animal["id"]].data)
        # Where it alerts moved to the alert list (0.43): the animal's own copy goes on its next save.
        moved = {"alert_at", "critical_at"}
        changed = {k: (before.get(k), after.get(k)) for k in {*before, *after} - moved if before.get(k) != after.get(k)}
        assert not {k: v for k, v in changed.items() if v[0] not in (None, "", [], False)}, changed


async def test_the_page_runs_the_alerts_tab(hass, watch):
    """The detector's page makes, changes, tests and removes alerts, and changes people:
    the same commands as the sidebar page, so both pages hold the same settings."""
    from homeassistant.core import callback

    ask = await _page(hass, watch, "pw")
    entry = watch["entry"]
    assert (await ask("ws", given="", type="neighborhood_watch/alerts"))["password"] is True

    changed = []
    hass.bus.async_listen("neighborhood_watch_alerts_changed", callback(lambda e: changed.append(1)))
    shown = (await ask("ws", type="neighborhood_watch/alerts"))["result"]
    assert shown["loaded"] and [p["name"] for p in shown["people"]] == ["Ann", "Bo"]
    bo = shown["people"][1]["id"]

    alert = {"what": ["raccoon"], "where": ["*"], "ring": True, "sure": "low", "every": True, "start": "20:00", "end": "08:00"}
    made = (await ask("ws", type="neighborhood_watch/alerts/save", data={"alert": alert}))["result"]["id"]
    saved = next(a for a in entry.options["alert_list"] if a["id"] == made)
    assert (saved["what"], saved["ring"], saved["start"], saved["end"]) == (["raccoon"], True, "20:00:00", "08:00:00")
    assert changed

    assert "result" in await ask("ws", type="neighborhood_watch/alerts/toggle", data={"alert_id": made, "person": bo, "on": False})
    listed = (await ask("ws", type="neighborhood_watch/alerts"))["result"]["alerts"]
    assert next(a for a in listed if a["id"] == made)["off"] == [bo]

    times = [["22:00", "06:00", [5, 6]]]
    assert "result" in await ask("ws", type="neighborhood_watch/person/save", data={"person_id": bo, "changes": {"quiet_times": times}})
    assert entry.options["people"][bo]["quiet_times"] == [["22:00:00", "06:00:00", [5, 6]]]

    ann = shown["people"][0]["id"]
    tested = (await ask("ws", type="neighborhood_watch/alerts/test", data={"alert_id": made, "person": ann}))["result"]
    assert tested["sent"] is True and watch["sent"][-1]["title"].startswith("TEST · Raccoon")

    refused = await ask("ws", type="neighborhood_watch/alerts/save", data={"alert": {"what": [], "where": ["*"]}})
    assert "result" not in refused and refused["error"]
    assert "refused" in (await ask("ws", type="neighborhood_watch/alerts/toggle", data={"alert_id": made}))["error"]
    # Only the Alerts tab's commands: nothing else of the sidebar page's.
    for other in ("neighborhood_watch/vision/train", "neighborhood_watch/roster", "config/core/update"):
        assert "doesn't know" in (await ask("ws", type=other, data={}))["error"]

    assert "result" in await ask("ws", type="neighborhood_watch/alerts/delete", data={"alert_id": made})
    assert all(a["id"] != made for a in entry.options["alert_list"])


def test_the_page_has_the_sidebar_pages_alerts_tab():
    """The vision service serves its own copy of the Alerts tab, which must not drift."""
    from pathlib import Path

    root = Path(__file__).parent.parent
    name = "neighborhood-watch-alerts.js"
    ours = root / "custom_components" / "neighborhood_watch" / "frontend" / name
    assert ours.read_text(encoding="utf-8") == (root / "vision" / name).read_text(encoding="utf-8")
    docker = (root / "vision" / "Dockerfile").read_text(encoding="utf-8")
    assert name in docker and "alerts-mount.js" in docker
